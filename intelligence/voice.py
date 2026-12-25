from collections import deque
import ctypes
from ctypes import wintypes
from dataclasses import dataclass
from io import BytesIO
import math
import os
from pathlib import Path
import re
import struct
import sys
import tempfile
import threading
import time
from typing import Any, Callable
import uuid
import wave


def _check_console_abort_key() -> bool:
    """Return True immediately on Windows if user pressed Esc, Q, or Ctrl+C."""
    if sys.platform != "win32":
        return False
    try:
        import msvcrt

        while msvcrt.kbhit():
            ch = msvcrt.getch()
            if ch in (b"\x1b", b"\x03", b"q", b"Q"):
                return True
    except Exception:
        pass
    return False

from google.genai import types

from agent.brain import BradyBrain
from config.settings import settings
from core.agent import AgentTurnResult
from core.safety import redact_secrets
from intelligence.tts import TTSEngine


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

_OS_HARDWARE_TARGETS = re.compile(
    r"\b(?:pc|computer|laptop|desktop|machine|windows|system)\b",
    re.IGNORECASE,
)

_STOP_ASSISTANT_PHRASES = (
    "shutdown",
    "shut down",
    "shut it down",
    "turn off",
    "power off",
    "stop listening",
    "stop talking",
    "stop recording",
    "stop now",
    "stop here",
    "stop it",
    "you can stop",
    "you can stop here",
    "stop brady",
    "brady stop",
    "go to sleep",
    "sleep mode",
    "standby",
    "stand by",
    "pause listening",
    "deactivate",
    "exit",
    "quit",
    "mute",
    "pause",
    "goodbye",
    "bye brady",
)


_BRADY_NAME_PATTERN = r"(?:brady|bradi|braidy|bradey|breedy|bready|prady|freddy|ब्राडी|ब्रेडी)"
_LEADING_FILLERS = r"(?:(?:uh|um|well|wait|so|oh|yo|alright|right|hey|ok|okay|please|listen|sorry|excuse\s+me)[\s,]+)*"
_PREPOSITION_BEFORE_NAME = re.compile(
    rf"\b(?:about|for|with|to|from|of|like|named|called|is|was|are|tell|ask)\s+{_BRADY_NAME_PATTERN}\b[.,!?]*$",
    re.IGNORECASE,
)


def extract_flexible_wake_command(
    transcript: str,
    wake_word: str = "hey brady",
) -> tuple[bool, str]:
    """
    Detect wake phrases tolerating common punctuation, conversational fillers,
    and trailing vocative addressing (e.g. 'Hey, Brady: ...', 'Wait, Brady open Chrome',
    'Click on Send, Brady'), while rejecting prepositional mentions ('talking about Brady')
    or unrelated words ('Hey, ready').
    Returns (wake_detected, remaining_command_text).
    """
    if not isinstance(transcript, str) or not transcript.strip():
        return False, ""

    text = transcript.strip()
    custom_wake = wake_word.strip().lower()
    variants: list[str] = []
    if custom_wake and custom_wake not in {"hey brady", "ok brady", "okay brady", "brady"}:
        variants.append(custom_wake)
    for phrase in variants:
        tokens = [re.escape(part) for part in phrase.split() if part]
        if not tokens:
            continue
        pattern = r"^\s*" + r"[\s,]+".join(tokens) + r"(?:[\s,:;!?.\-]+(.*))?$"
        match = re.match(pattern, text, flags=re.IGNORECASE | re.DOTALL)
        if match:
            remainder = (match.group(1) or "").strip()
            return True, remainder

    # 1. Leading wake phrase with optional short fillers ('Hey Brady ...', 'Okay, Brady: ...', 'Wait Brady ...')
    lead_match = re.match(
        rf"^\s*{_LEADING_FILLERS}{_BRADY_NAME_PATTERN}(?:[\s,:;!?.\-]+(.*))?$",
        text,
        flags=re.IGNORECASE | re.DOTALL,
    )
    if lead_match:
        remainder = (lead_match.group(1) or "").strip()
        return True, remainder

    # 2. Trailing vocative address ('Click on Send, Brady.', 'You can stop here Brady.')
    if not _PREPOSITION_BEFORE_NAME.search(text):
        trail_match = re.match(
            rf"^(.+?)[\s,;:\-]+(?:the\s+)?{_BRADY_NAME_PATTERN}[\s,.!?]*$",
            text,
            flags=re.IGNORECASE | re.DOTALL,
        )
        if trail_match:
            before = trail_match.group(1).strip(" ,;:-")
            if before:
                return True, before

    return False, text


_ALWAYS_STOP_PHRASES = (
    "stop listening",
    "pause listening",
    "stop live",
    "end live",
    "stop live listening",
    "stop live mode",
    "stop live voice",
    "stop hearing",
    "stop talking",
    "stop recording",
    "don t listen",
    "dont listen",
    "do not listen",
    "turn off live",
    "turn off mic",
    "turn off the mic",
    "turn off microphone",
    "stop the mic",
    "stop mic",
    "mute mic",
    "mute the mic",
    "mute microphone",
    "mute listening",
    "stop brady",
    "brady stop",
    "stop now brady",
    "stop here brady",
    "stop it brady",
    "you can stop brady",
    "you can stop here brady",
    "please stop brady",
    "ok stop brady",
    "okay stop brady",
    "pause brady",
    "brady pause",
    "mute brady",
    "brady mute",
    "brady shutdown",
    "brady shut down",
    "brady shut it down",
    "shut it down brady",
    "shutdown brady",
    "shut down brady",
    "please shutdown brady",
    "please shut down brady",
    "brady go to sleep",
    "go to sleep brady",
    "brady sleep",
    "sleep brady",
    "brady exit",
    "exit brady",
    "brady quit",
    "quit brady",
    "brady turn off",
    "turn off brady",
    "brady power off",
    "power off brady",
    "brady standby",
    "brady stand by",
    "standby brady",
    "stand by brady",
    "brady deactivate",
    "deactivate brady",
    "brady off",
    "brady that is enough",
    "brady thats enough",
    "bye brady",
    "goodbye brady",
)

_BARE_EXACT_STOP_PHRASES = frozenset({
    "stop",
    "shutdown",
    "shut down",
    "stop it",
    "stop now",
    "stop here",
    "stop talking",
    "quit",
    "exit",
    "goodbye",
    "good bye",
    "go to sleep",
    "sleep mode",
    "standby",
    "stand by",
    "deactivate",
})

_STOP_VERB_RE = re.compile(
    r"\b(?:stop|shutdown|shut\s+down|shut\s+it\s+down|sleep|mute|pause|exit|quit|deactivate|standby|stand\s+by|turn\s+off|power\s+off)\b",
    re.IGNORECASE,
)

_NON_ASSISTANT_STOP_OBJECT_RE = re.compile(
    r"\b(?:stop|shut\s+down|turn\s+off|power\s+off|pause|mute)\s+(?:the|this|that|my|a|an)\s+"
    r"(?!mic\b|microphone\b|live\b|listening\b|voice\b|session\b|assistant\b|brady\b|bradi\b|braidy\b|bradey\b)\w+"
    r"|\b(?:stop|pause|mute)\s+(?:music|video|song|track|stream|movie|audio|media|playback|timer|alarm|download|recording\s+of|lights|tv|fan|ac)\b",
    re.IGNORECASE,
)

_BRADY_WORD_RE = re.compile(rf"\b{_BRADY_NAME_PATTERN}\b", re.IGNORECASE)


_ACTIVE_STOP_TASK_RE = re.compile(
    r"^(?:(?:hey|ok|okay|please|uh|um|wait)\s+)*(?:brady\s+)?"
    r"(?:stop(?:\s+(?:it|now|that|this|here|painting|drawing|sketching|art|working|doing\s+that|the\s+task|task|current\s+task|everything|action|the\s+action|please))?"
    r"|cancel(?:\s+(?:it|that|this|now|the\s+task|task|painting|drawing))?"
    r"|abort(?:\s+(?:it|that|now|task|the\s+task|painting|drawing))?"
    r"|halt|freeze|never\s*mind|enough|hold\s+on|stop\s+brady|brady\s+stop)$",
    re.IGNORECASE,
)

_ACTIVE_REPLACE_PREFIX_RE = re.compile(
    r"^(?:(?:hey|ok|okay|please)\s+)*(?:brady[\s,]+)?"
    r"(?:stop(?:\s+(?:that|it|painting|drawing|this|now))?[\s,]+(?:and\s+)?"
    r"|no[\s,]+(?:actually\s+|instead\s+)?"
    r"|actually[\s,]+"
    r"|instead(?:\s+of\s+that)?[\s,]+"
    r"|forget\s+(?:that|it)[\s,]+"
    r"|cancel\s+(?:that|it)[\s,]+and\s+"
    r"|never\s*mind[\s,]+"
    r"|wait[\s,]+(?!a\s+(?:second|sec|minute|min|moment)\b|up\b|please\b))"
    r"(.+)$",
    re.IGNORECASE,
)

_ACTIVE_APPEND_PREFIX_RE = re.compile(
    r"^(?:(?:hey|ok|okay|please)\s+)*(?:brady[\s,]+)?"
    r"(?:and\s+also|also|plus|after\s+(?:that|this)|then|next|when\s+(?:you(?:'re| are)\s+)?done)[\s,]+(.+)$",
    re.IGNORECASE,
)


def classify_active_task_voice_command(
    transcript: str,
    wake_word: str = "hey brady",
) -> dict[str, Any]:
    """
    Classify live microphone speech heard WHILE Brady is actively executing a task
    (e.g. painting in MS Paint, generating art, browsing, or running multi-step tools).

    Actions:
    - 'ignore': blank or Whisper hallucination noise (never aborts a task)
    - 'stop_assistant': explicitly turn off/stop the live mic itself
    - 'stop_task': immediately stop the ongoing task on the spot while keeping live mic ON
    - 'overlay_replace': immediately interrupt the current task and run `command` next
    - 'overlay_append': queue extra `command` to execute right after the current task finishes
    """
    clean = (transcript or "").strip()
    if not clean:
        return {"action": "ignore", "command": ""}

    normalized_full = " ".join(re.sub(r"[^a-z0-9\s]", " ", clean.lower()).split())
    if not normalized_full or len(normalized_full) <= 1 or normalized_full in _WHISPER_HALLUCINATION_PHRASES:
        return {"action": "ignore", "command": ""}

    has_pc_target = bool(_OS_HARDWARE_TARGETS.search(clean))

    # 1. Explicit live-mic shutdown phrases (keep distinct from stopping just the task)
    _MIC_OFF_PHRASES = (
        "stop listening",
        "pause listening",
        "stop live",
        "end live",
        "stop live listening",
        "stop live mode",
        "stop live voice",
        "turn off live",
        "turn off mic",
        "turn off the mic",
        "turn off microphone",
        "stop the mic",
        "stop mic",
        "mute mic",
        "mute the mic",
        "mute microphone",
        "mute listening",
        "bye brady",
        "goodbye brady",
        "brady shutdown",
        "brady shut down",
        "shutdown brady",
        "shut down brady",
    )
    if not has_pc_target and any(re.search(rf"\b{re.escape(p)}\b", normalized_full) for p in _MIC_OFF_PHRASES):
        return {
            "action": "stop_assistant",
            "command": clean,
            "reply": "Stopped the task and paused voice mode.",
        }

    # 2. Pure stop-current-task phrases (keeps Live Mic active!)
    if not has_pc_target and _ACTIVE_STOP_TASK_RE.match(normalized_full):
        return {
            "action": "stop_task",
            "command": "",
            "reply": "Stopped.",
        }

    # 3. Trailing stop-task phrases ("you can stop painting now", "cancel that brady")
    if (
        not has_pc_target
        and len(normalized_full.split()) <= 7
        and re.search(r"\b(?:stop|cancel|abort|halt|freeze)\b", normalized_full)
        and re.search(r"\b(?:painting|drawing|sketching|this|that|it|now|task|action|here|brady|bradi|braidy|bradey)\b", normalized_full)
        and not re.search(r"\band\b|\bthen\b|\binstead\b", normalized_full)
    ):
        return {
            "action": "stop_task",
            "command": "",
            "reply": "Stopped.",
        }

    # 4. Additive overlay ("also open notepad", "after that save it", "plus check the time")
    append_match = _ACTIVE_APPEND_PREFIX_RE.match(clean)
    if append_match:
        extra = append_match.group(1).strip(" ,.;:!?")
        if extra:
            return {
                "action": "overlay_append",
                "command": extra,
                "reply": f"Got it — I'll do that next: {extra}",
            }

    # 5. Immediate redirect / replace ("instead draw a star", "no, open Chrome", "stop and draw a cat")
    replace_match = _ACTIVE_REPLACE_PREFIX_RE.match(clean)
    if replace_match:
        replacement = replace_match.group(1).strip(" ,.;:!?")
        if replacement:
            if not has_pc_target and _ACTIVE_STOP_TASK_RE.match(" ".join(re.sub(r"[^a-z0-9\s]", " ", replacement.lower()).split())):
                return {"action": "stop_task", "command": "", "reply": "Stopped."}
            return {
                "action": "overlay_replace",
                "command": replacement,
                "reply": f"Stopping and switching to: {replacement}",
            }

    # 6. Any other spoken command while busy: strip wake prefix if present and queue as overlay
    woke, remainder = extract_flexible_wake_command(clean, wake_word=wake_word)
    cmd = (remainder if woke else clean).strip(" ,.;:")
    if not cmd:
        return {"action": "ignore", "command": ""}
    norm_cmd = " ".join(re.sub(r"[^a-z0-9\s]", " ", cmd.lower()).split())
    if not has_pc_target and _ACTIVE_STOP_TASK_RE.match(norm_cmd):
        return {"action": "stop_task", "command": "", "reply": "Stopped."}
    if norm_cmd in _WHISPER_HALLUCINATION_PHRASES or len(norm_cmd) <= 2 or norm_cmd in {
        "wait a second", "wait a sec", "wait a minute", "wait a min",
        "wait a moment", "wait up", "wait please", "hold on", "just a second", "one second",
    }:
        return {"action": "ignore", "command": ""}
    return {
        "action": "overlay_append",
        "command": cmd,
        "reply": f"Queued next: {cmd}",
    }


def classify_local_voice_intent(
    transcript: str,
    wake_word: str = "hey brady",
    require_wake_word: bool = False,
    follow_up_active: bool = False,
) -> dict[str, Any]:
    """
    Deterministic pre-LLM router:
    - 'Hey Brady shutdown' / 'stop listening' (without PC/computer/laptop) stops Brady locally.
    - Explicit PC power requests ('shut down my PC') pass through to Brady's gated power_action tool.
    - Enforces optional wake-word gating with follow-up window support.
    """
    clean = (transcript or "").strip()
    if not clean:
        return {"handled_locally": True, "action": "ignore", "woke": False, "command": ""}

    normalized_full = " ".join(re.sub(r"[^a-z0-9\s]", " ", clean.lower()).split())
    has_pc_target = bool(_OS_HARDWARE_TARGETS.search(clean))
    has_non_assistant_target = bool(_NON_ASSISTANT_STOP_OBJECT_RE.search(normalized_full))
    if not has_pc_target:
        if normalized_full in _BARE_EXACT_STOP_PHRASES:
            return {
                "handled_locally": True,
                "action": "stop_assistant",
                "woke": True,
                "command": clean,
                "reply": "Stopping voice mode. Say 'Hey Brady' when you need me again.",
            }
        if not has_non_assistant_target:
            for phrase in _ALWAYS_STOP_PHRASES:
                if re.search(rf"\b{re.escape(phrase)}\b", normalized_full):
                    return {
                        "handled_locally": True,
                        "action": "stop_assistant",
                        "woke": True,
                        "command": clean,
                        "reply": "Stopping voice mode. Say 'Hey Brady' when you need me again.",
                    }
            # Natural short phrases naming Brady + a stop verb (e.g. "You can stop here Brady", "Brady, please shut down")
            if (
                len(normalized_full.split()) <= 10
                and _BRADY_WORD_RE.search(normalized_full)
                and _STOP_VERB_RE.search(normalized_full)
            ):
                return {
                    "handled_locally": True,
                    "action": "stop_assistant",
                    "woke": True,
                    "command": clean,
                    "reply": "Stopping voice mode. Say 'Hey Brady' when you need me again.",
                }

    woke, remainder = extract_flexible_wake_command(clean, wake_word=wake_word)
    if require_wake_word and not woke and not follow_up_active:
        return {"handled_locally": True, "action": "ignore", "woke": False, "command": ""}

    command_text = remainder if woke else clean
    if woke and not command_text:
        return {
            "handled_locally": True,
            "action": "wake_only",
            "woke": True,
            "command": "",
            "reply": "Yes, I'm listening.",
        }

    normalized = re.sub(r"[^a-z0-9\s]", " ", command_text.lower())
    normalized = " ".join(normalized.split())

    # Critical safety rule: any shutdown/stop/sleep without an explicit PC target ONLY stops Brady!
    # Require either the Brady wake prefix or an unambiguous assistant-stop phrase so ambient sentences
    # containing words like "shut down" or "exit" don't accidentally kill live listening.
    _UNAMBIGUOUS_BARE_STOPS = (
        "stop listening",
        "pause listening",
        "stop live",
        "go to sleep",
        "sleep mode",
        "bye brady",
        "pause brady",
        "stop brady",
    )
    if not has_pc_target and not has_non_assistant_target:
        phrases_to_check = _STOP_ASSISTANT_PHRASES if woke else _UNAMBIGUOUS_BARE_STOPS
        for phrase in phrases_to_check:
            if re.search(rf"\b{re.escape(phrase)}\b", normalized):
                return {
                    "handled_locally": True,
                    "action": "stop_assistant",
                    "woke": woke,
                    "command": command_text,
                    "reply": "Stopping voice mode. Say 'Hey Brady' when you need me again.",
                }
        if woke and normalized in {
            "stop",
            "sleep",
            "shut down",
            "shutdown",
            "shut it down",
            "off",
            "please stop",
            "please shut down",
            "please shutdown",
            "stop now",
            "stop here",
            "stop it",
            "you can stop",
            "you can stop here",
            "exit",
            "quit",
            "mute",
            "pause",
            "deactivate",
            "standby",
            "stand by",
            "go to sleep",
        }:
            return {
                "handled_locally": True,
                "action": "stop_assistant",
                "woke": woke,
                "command": command_text,
                "reply": "Stopping voice mode. Say 'Hey Brady' when you need me again.",
            }

    return {
        "handled_locally": False,
        "action": "dispatch",
        "woke": woke,
        "command": command_text,
    }


def record_microphone_wav(
    duration_seconds: float | None = None,
    wait_for_stop: Callable[[], None] | None = None,
    sample_rate: int = 16000,
) -> bytes:
    """Record 16-bit mono PCM WAV audio from the default Windows microphone using winmm MCI."""
    if sys.platform != "win32":
        raise RuntimeError("Built-in live microphone capture is currently supported on Windows only.")
    if duration_seconds is not None:
        if isinstance(duration_seconds, bool) or not isinstance(duration_seconds, (int, float)):
            raise ValueError("duration_seconds must be a number.")
        if not (0.2 <= float(duration_seconds) <= 60.0):
            raise ValueError("duration_seconds must be between 0.2 and 60.0 seconds.")
    if isinstance(sample_rate, bool) or not isinstance(sample_rate, int) or sample_rate <= 0:
        raise ValueError("sample_rate must be a positive integer.")

    winmm = ctypes.windll.winmm
    if winmm.waveInGetNumDevs() <= 0:
        raise RuntimeError("No microphone input device detected on this PC.")

    def _mci(cmd: str) -> None:
        err = winmm.mciSendStringW(cmd, None, 0, 0)
        if err:
            buf = ctypes.create_unicode_buffer(256)
            winmm.mciGetErrorStringW(err, buf, 256)
            raise RuntimeError(f"Microphone MCI error ({err}): {buf.value}")

    fd, tmp_name = tempfile.mkstemp(suffix=".wav")
    os.close(fd)
    tmp_path = Path(tmp_name)
    alias = f"bradyrec_{uuid.uuid4().hex[:10]}"

    try:
        _mci(f"open new Type waveaudio Alias {alias}")
        _mci(
            f"set {alias} time format ms bitspersample 16 channels 1 "
            f"samplespersec {sample_rate} alignment 2 bytespersec {sample_rate * 2}"
        )
        _mci(f"record {alias}")

        if duration_seconds is not None:
            time.sleep(float(duration_seconds))
        elif wait_for_stop is not None:
            wait_for_stop()
        else:
            input("Listening... Press Enter to stop recording: ")

        _mci(f"stop {alias}")
        _mci(f'save {alias} "{tmp_path}"')
    finally:
        try:
            _mci(f"close {alias}")
        except Exception:
            pass
        data = tmp_path.read_bytes() if tmp_path.exists() else b""
        tmp_path.unlink(missing_ok=True)

    if not data:
        raise RuntimeError("Microphone recording produced empty audio.")
    return data


class _WAVEFORMATEX(ctypes.Structure):
    _fields_ = [
        ("wFormatTag", wintypes.WORD),
        ("nChannels", wintypes.WORD),
        ("nSamplesPerSec", wintypes.DWORD),
        ("nAvgBytesPerSec", wintypes.DWORD),
        ("nBlockAlign", wintypes.WORD),
        ("wBitsPerSample", wintypes.WORD),
        ("cbSize", wintypes.WORD),
    ]


class _WAVEHDR(ctypes.Structure):
    _fields_ = [
        ("lpData", ctypes.c_void_p),
        ("dwBufferLength", wintypes.DWORD),
        ("dwBytesRecorded", wintypes.DWORD),
        ("dwUser", ctypes.c_void_p),
        ("dwFlags", wintypes.DWORD),
        ("dwLoops", wintypes.DWORD),
        ("lpNext", ctypes.c_void_p),
        ("reserved", ctypes.c_void_p),
    ]


def _pcm_to_wav_bytes(pcm_chunks: list[bytes], sample_rate: int = 16000) -> bytes:
    buf = BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(b"".join(pcm_chunks))
    return buf.getvalue()


def _drain_stream(stream, frame_samples: int) -> None:
    """Discard stale queued PCM frames accumulated while processing previous turns or TTS."""
    try:
        for _ in range(64):
            avail = int(getattr(stream, "read_available", 0) or 0)
            if avail <= 0:
                break
            take = min(avail, frame_samples * 8)
            if take <= 0:
                break
            stream.read(take)
    except Exception:
        pass


def _record_vad_webrtcvad(
    sample_rate: int = 16000,
    silence_seconds: float = 0.45,
    listen_timeout_seconds: float = 20.0,
    max_utterance_seconds: float = 25.0,
    min_speech_rms: float = 0.008,
    is_tts_speaking: Callable[[], bool] | None = None,
    stop_event: threading.Event | None = None,
    on_barge_in: Callable[[], None] | None = None,
    existing_stream: Any | None = None,
    on_partial: Callable[[str], None] | None = None,
    partial_transcriber: Callable[[bytes], str | None] | None = None,
    partial_interval_seconds: float = 0.55,
) -> bytes | None:
    """High-accuracy speech capture using sounddevice + WebRTC VAD + live partial streaming + barge-in."""
    import sounddevice as sd
    import webrtcvad

    vad = webrtcvad.Vad(2)
    frame_samples = int(sample_rate * 0.03)  # 30 ms frames required by WebRTC VAD
    pre_roll: deque[bytes] = deque(maxlen=16)  # ~480 ms pre-roll so first words aren't clipped
    noise_window: deque[float] = deque(maxlen=25)
    recorded_chunks: list[bytes] = []
    speaking = False
    consecutive_speech = 0
    barge_in_frames = 0
    start_time = time.monotonic()
    speech_started_at = 0.0
    last_speech_at = 0.0
    last_partial_at = 0.0
    partial_busy = threading.Event()
    last_partial_text = ""

    def _maybe_emit_partial(now_t: float) -> None:
        nonlocal last_partial_at
        if on_partial is None or partial_transcriber is None:
            return
        if partial_busy.is_set():
            return
        if (now_t - speech_started_at) < 0.45 or (now_t - last_partial_at) < partial_interval_seconds:
            return
        if not recorded_chunks:
            return
        last_partial_at = now_t
        snapshot_pcm = b"".join(recorded_chunks)
        partial_busy.set()

        def _worker() -> None:
            nonlocal last_partial_text
            try:
                txt = (partial_transcriber(snapshot_pcm) or "").strip()
                if txt and txt != last_partial_text and not (stop_event is not None and stop_event.is_set()):
                    last_partial_text = txt
                    on_partial(txt)
            except Exception:
                pass
            finally:
                partial_busy.clear()

        threading.Thread(target=_worker, daemon=True, name="brady-stt-partial").start()

    def _loop(stream) -> bytes | None:
        nonlocal speaking, consecutive_speech, barge_in_frames
        nonlocal start_time, speech_started_at, last_speech_at
        if existing_stream is not None:
            _drain_stream(stream, frame_samples)
        was_tts_speaking = False
        while True:
            if stop_event is not None and stop_event.is_set():
                return None
            if _check_console_abort_key():
                raise KeyboardInterrupt("Live voice stopped by user keypress.")
            now = time.monotonic()
            if not speaking and (now - start_time) >= listen_timeout_seconds:
                return None
            if speaking and (now - last_speech_at) >= silence_seconds:
                break
            if speaking and (now - speech_started_at) >= max_utterance_seconds:
                break

            raw_frame, _ = stream.read(frame_samples)
            if stop_event is not None and stop_event.is_set():
                return None
            pcm = bytes(raw_frame)
            if len(pcm) < frame_samples * 2:
                continue

            samples = struct.unpack(f"<{frame_samples}h", pcm)
            rms = math.sqrt(sum(s * s for s in samples) / frame_samples) / 32768.0
            try:
                is_voiced = vad.is_speech(pcm, sample_rate)
            except Exception:
                is_voiced = True

            if is_tts_speaking is not None and is_tts_speaking():
                was_tts_speaking = True
                # Allow loud direct human barge-in to interrupt Brady's TTS immediately
                if on_barge_in is not None and is_voiced and rms >= max(min_speech_rms * 6.5, 0.048):
                    barge_in_frames += 1
                    pre_roll.append(pcm)
                    if barge_in_frames >= 4:
                        try:
                            on_barge_in()
                        except Exception:
                            pass
                        was_tts_speaking = False
                        speaking = True
                        speech_started_at = time.monotonic()
                        last_speech_at = speech_started_at
                        recorded_chunks.extend(pre_roll)
                        barge_in_frames = 0
                else:
                    barge_in_frames = 0
                    pre_roll.clear()
                    consecutive_speech = 0
                    start_time = time.monotonic()
                continue

            if was_tts_speaking:
                was_tts_speaking = False
                if existing_stream is not None:
                    _drain_stream(stream, frame_samples)
                pre_roll.clear()
                noise_window.clear()
                consecutive_speech = 0
                barge_in_frames = 0
                start_time = time.monotonic()
                continue

            barge_in_frames = 0
            noise_floor = (sum(noise_window) / len(noise_window)) if noise_window else min_speech_rms * 0.4
            energy_thresh = max(min_speech_rms, min(noise_floor * 2.2, 0.038))
            speech_frame = is_voiced and (rms >= energy_thresh)

            if not speaking:
                if not speech_frame:
                    noise_window.append(rms)
                    pre_roll.append(pcm)
                    consecutive_speech = 0
                else:
                    consecutive_speech += 1
                    pre_roll.append(pcm)
                    if consecutive_speech >= 4:  # ~120 ms sustained speech filters clicks/coughs; 480ms pre-roll keeps first word
                        speaking = True
                        speech_started_at = time.monotonic()
                        last_speech_at = speech_started_at
                        recorded_chunks.extend(pre_roll)
            else:
                recorded_chunks.append(pcm)
                now_p = time.monotonic()
                if is_voiced and rms >= max(min_speech_rms * 0.75, min(noise_floor * 1.9, 0.032)):
                    last_speech_at = now_p
                _maybe_emit_partial(now_p)
        if not recorded_chunks:
            return None
        return _pcm_to_wav_bytes(recorded_chunks, sample_rate=sample_rate)

    if existing_stream is not None:
        return _loop(existing_stream)

    with sd.RawInputStream(
        samplerate=sample_rate,
        channels=1,
        dtype="int16",
        blocksize=frame_samples,
    ) as stream:
        return _loop(stream)


def _record_vad_winmm(
    sample_rate: int = 16000,
    silence_seconds: float = 0.45,
    listen_timeout_seconds: float = 20.0,
    max_utterance_seconds: float = 25.0,
    min_speech_rms: float = 0.015,
    is_tts_speaking: Callable[[], bool] | None = None,
    stop_event: threading.Event | None = None,
) -> bytes | None:
    """Zero-dependency Windows MCI waveIn fallback VAD."""
    winmm = ctypes.windll.winmm
    if winmm.waveInGetNumDevs() <= 0:
        raise RuntimeError("No microphone input device detected on this PC.")

    whdr_done = 0x00000001
    wave_format_pcm = 1
    wave_mapper = 0xFFFFFFFF

    fmt = _WAVEFORMATEX(wave_format_pcm, 1, sample_rate, sample_rate * 2, 2, 16, 0)
    hwi = wintypes.HANDLE()
    open_err = winmm.waveInOpen(ctypes.byref(hwi), wave_mapper, ctypes.byref(fmt), 0, 0, 0)
    if open_err != 0:
        err_buf = ctypes.create_unicode_buffer(256)
        winmm.waveInGetErrorTextW(open_err, err_buf, 256)
        raise RuntimeError(f"Could not open Windows microphone ({open_err}): {err_buf.value}")

    chunk_bytes = int(sample_rate * 0.1) * 2
    buffers = [(ctypes.create_string_buffer(chunk_bytes), _WAVEHDR()) for _ in range(4)]

    try:
        for raw_buf, hdr in buffers:
            hdr.lpData = ctypes.addressof(raw_buf)
            hdr.dwBufferLength = chunk_bytes
            winmm.waveInPrepareHeader(hwi, ctypes.byref(hdr), ctypes.sizeof(hdr))
            winmm.waveInAddBuffer(hwi, ctypes.byref(hdr), ctypes.sizeof(hdr))

        winmm.waveInStart(hwi)

        pre_roll: deque[bytes] = deque(maxlen=4)
        ambient_samples: deque[float] = deque(maxlen=20)
        recorded_chunks: list[bytes] = []
        speaking = False
        start_time = time.monotonic()
        speech_started_at = 0.0
        last_speech_at = 0.0

        while True:
            if stop_event is not None and stop_event.is_set():
                return None
            if _check_console_abort_key():
                raise KeyboardInterrupt("Live voice stopped by user keypress.")
            now = time.monotonic()
            if not speaking and (now - start_time) >= listen_timeout_seconds:
                return None
            if speaking and (now - last_speech_at) >= silence_seconds:
                break
            if speaking and (now - speech_started_at) >= max_utterance_seconds:
                break

            got_chunk = False
            for raw_buf, hdr in buffers:
                if hdr.dwFlags & whdr_done:
                    got_chunk = True
                    n_bytes = int(hdr.dwBytesRecorded)
                    if n_bytes >= 2:
                        pcm = raw_buf.raw[: n_bytes - (n_bytes % 2)]
                        if is_tts_speaking is not None and is_tts_speaking():
                            pre_roll.clear()
                            start_time = time.monotonic()
                        else:
                            n_samples = len(pcm) // 2
                            samples = struct.unpack(f"<{n_samples}h", pcm)
                            rms = math.sqrt(sum(s * s for s in samples) / max(1, n_samples)) / 32768.0

                            if not speaking:
                                if len(ambient_samples) < 3:
                                    ambient_samples.append(rms)
                                    pre_roll.append(pcm)
                                else:
                                    noise_floor = sum(ambient_samples) / len(ambient_samples)
                                    threshold = max(min_speech_rms, noise_floor * 2.8)
                                    if rms >= threshold:
                                        speaking = True
                                        speech_started_at = time.monotonic()
                                        last_speech_at = speech_started_at
                                        recorded_chunks.extend(pre_roll)
                                        recorded_chunks.append(pcm)
                                    else:
                                        ambient_samples.append(rms)
                                        pre_roll.append(pcm)
                            else:
                                recorded_chunks.append(pcm)
                                noise_floor = sum(ambient_samples) / max(1, len(ambient_samples))
                                threshold = max(min_speech_rms * 0.8, noise_floor * 2.2)
                                if rms >= threshold:
                                    last_speech_at = time.monotonic()

                    hdr.dwFlags &= ~whdr_done
                    winmm.waveInAddBuffer(hwi, ctypes.byref(hdr), ctypes.sizeof(hdr))

            if not got_chunk:
                time.sleep(0.02)
    finally:
        winmm.waveInStop(hwi)
        winmm.waveInReset(hwi)
        for _, hdr in buffers:
            winmm.waveInUnprepareHeader(hwi, ctypes.byref(hdr), ctypes.sizeof(hdr))
        winmm.waveInClose(hwi)

    if not recorded_chunks:
        return None
    return _pcm_to_wav_bytes(recorded_chunks, sample_rate=sample_rate)


def record_vad_utterance_wav(
    sample_rate: int = 16000,
    silence_seconds: float = 0.45,
    listen_timeout_seconds: float = 20.0,
    max_utterance_seconds: float = 25.0,
    min_speech_rms: float = 0.008,
    is_tts_speaking: Callable[[], bool] | None = None,
    stop_event: threading.Event | None = None,
    on_barge_in: Callable[[], None] | None = None,
    existing_stream: Any | None = None,
    on_partial: Callable[[str], None] | None = None,
    partial_transcriber: Callable[[bytes], str | None] | None = None,
) -> bytes | None:
    """
    Continuously monitor the Windows microphone using WebRTC VAD (with winmm fallback)
    and return one spoken utterance WAV, or None on listen timeout.
    """
    if sys.platform != "win32":
        raise RuntimeError("Built-in VAD microphone capture is currently supported on Windows only.")
    if sample_rate <= 0 or silence_seconds <= 0 or listen_timeout_seconds <= 0 or max_utterance_seconds <= 0:
        raise ValueError("Audio timing and rate parameters must be positive.")

    try:
        return _record_vad_webrtcvad(
            sample_rate=sample_rate,
            silence_seconds=silence_seconds,
            listen_timeout_seconds=listen_timeout_seconds,
            max_utterance_seconds=max_utterance_seconds,
            min_speech_rms=min_speech_rms,
            is_tts_speaking=is_tts_speaking,
            stop_event=stop_event,
            on_barge_in=on_barge_in,
            existing_stream=existing_stream,
            on_partial=on_partial,
            partial_transcriber=partial_transcriber,
        )
    except Exception:
        return _record_vad_winmm(
            sample_rate=sample_rate,
            silence_seconds=silence_seconds,
            listen_timeout_seconds=listen_timeout_seconds,
            max_utterance_seconds=max_utterance_seconds,
            min_speech_rms=min_speech_rms,
            is_tts_speaking=is_tts_speaking,
            stop_event=stop_event,
        )


BRADY_WHISPER_INITIAL_PROMPT = (
    "Hey Brady, open Chrome, open Brave, open YouTube, play, pause, resume, mute, next video, "
    "previous video, scroll down, click, type, search, send email, forward message, subscribe. "
    "Natural Indian English with occasional Telugu or Hindi words."
)

# Visible desktop/OS actions where the user already sees the result — no TTS narration needed in 'smart' mode.
ACTION_SILENT_TOOLS = frozenset({
    "open_application",
    "open_url_in_browser",
    "focus_window",
    "window_action",
    "snap_window",
    "tile_windows",
    "visual_click",
    "ui_click",
    "ui_type",
    "navigate_menu_path",
    "gui_click",
    "gui_type",
    "gui_hotkey",
    "gui_scroll",
    "gui_drag",
    "set_volume",
    "set_mute",
    "set_brightness",
    "write_clipboard",
    "replace_focused_editor",
    "copy_image_to_clipboard",
    "copy_file_to_clipboard",
    "select_file_in_dialog",
    "browser_navigate",
    "browser_click",
    "browser_type",
    "browser_press_key",
    "browser_fill_form_batch",
    "execute_organize_directory",
    "execute_smart_organize",
    "execute_batch_rename",
    "undo_last_file_action",
    "append_excel_rows",
    "write_excel_cells",
    "create_slide_table",
    "append_docx_notes",
    "paint_open",
    "paint_draw_preset",
    "paint_draw_scene",
    "paint_generate_art",
    "paint_trace_reference",
    "paint_live_draw",
    "paint_live_sketch_image",
    "capture_photo",
    "watch_and_capture",
    "power_action",
    "cancel_pending_shutdown",
    "manage_task",
    "manage_reminder",
    "save_user_memory",
    "wait_for_window",
})

# Read/query tools where the user explicitly asked for spoken information back.
ANSWER_SPEAK_TOOLS = frozenset({
    "get_time",
    "get_system_info",
    "get_volume",
    "get_brightness",
    "search_web",
    "fetch_webpage",
    "analyze_screen",
    "analyze_image_file",
    "search_memories",
    "list_projects_and_tasks",
    "list_open_windows",
    "list_installed_apps",
    "list_files",
    "list_permitted_directory",
    "read_permitted_file",
    "read_clipboard",
    "read_focused_editor",
    "ui_read_text",
    "inspect_app_ui",
    "browser_read_page",
    "extract_document_text",
    "inspect_project_status",
    "search_files",
    "list_undo_history",
})


def should_speak_turn(
    turn: AgentTurnResult,
    *,
    speak_replies: bool = True,
    reply_mode: str = "smart",
) -> tuple[bool, str]:
    """
    Decide whether Brady should synthesize TTS for a finished turn.
    In 'smart' (action-silent live mode), visible desktop actions skip TTS completely
    so latency drops and the microphone stays immediately open for the next command.
    """
    if not speak_replies:
        return False, "muted"
    mode = str(reply_mode or "smart").strip().lower()
    if mode == "off":
        return False, "muted"
    if mode == "always":
        return True, "always"
    if turn.approval_request is not None:
        return True, "approval"
    if getattr(turn, "interrupted", False):
        return False, "interrupted"

    events = list(turn.tool_events or [])
    if not events:
        return True, "answer"

    saw_action = False
    saw_answer = False
    saw_error = False
    saw_stop = False
    for ev in events:
        if not isinstance(ev, dict):
            continue
        tname = str(ev.get("tool") or "").strip().lower()
        res = ev.get("result")
        if isinstance(res, dict) and res.get("success") is False and not res.get("interrupted"):
            saw_error = True
        if tname == "assistant_control":
            saw_stop = True
        elif tname in ANSWER_SPEAK_TOOLS:
            saw_answer = True
        elif tname in ACTION_SILENT_TOOLS:
            saw_action = True

    if saw_error:
        return True, "error"
    if saw_stop and not saw_answer:
        return True, "control_stop"
    if saw_answer:
        return True, "answer"
    if saw_action:
        return False, "action_visible"
    return True, "answer"

_WHISPER_HALLUCINATION_PHRASES = {
    "you",
    "thank you",
    "thank you very much",
    "thanks for watching",
    "thank you for watching",
    "subscribe",
    "please subscribe",
    "like and subscribe",
    "see you in the next video",
    "music",
    "applause",
    "laughter",
    "silence",
    "beep",
    "bye",
    "bye bye",
    "hmm",
    "uh",
    "um",
    "oh",
    "ah",
    "eh",
    "mm",
    "mmm",
    "huh",
    "shh",
    "wow",
    "yeah",
    "okay",
    "ok",
    "right",
    "subtitles by",
    "translated by",
    "copyright",
    "amara org",
}


def parse_spoken_approval(
    transcript: str,
    strict_tool: str | None = None,
    expected_action: str | None = None,
) -> bool | None:
    """
    Interpret spoken yes/no confirmation safely (returns None if ambiguous).
    For strict destructive power actions (shutdown/restart), casual 'okay'/'sure' are ignored
    and an explicit confirmation word ('confirm' / action keyword) is required.
    """
    if not isinstance(transcript, str) or not transcript.strip():
        return None
    cleaned = transcript.lower()
    tokens = {word.strip(".,!?;:\"'") for word in cleaned.split()}

    affirmative = {
        "yes", "yeah", "yep", "yup", "approve", "approved", "allow",
        "confirm", "okay", "ok", "sure", "grant", "granted", "proceed",
    }
    negative = {"no", "nope", "nah", "deny", "denied", "cancel", "stop", "abort", "dont", "don't"}

    has_no = bool(tokens & negative)
    if strict_tool == "power_action" and (expected_action or "").lower() in {"shutdown", "restart"}:
        if has_no:
            return False
        explicit_confirm = (
            "confirm" in tokens
            or "shut down" in cleaned
            or "shutdown" in cleaned
            or "restart" in cleaned
            or ("yes" in tokens and bool(_OS_HARDWARE_TARGETS.search(cleaned)))
        )
        return True if explicit_confirm else None

    has_yes = bool(tokens & affirmative)
    if has_yes and not has_no:
        return True
    if has_no and not has_yes:
        return False
    return None


def _cleanup_zero_byte_hf_incomplete(model_name: str) -> None:
    """Remove stalled 0-byte .incomplete downloads from interrupted hf_xet runs."""
    try:
        cache_root = Path.home() / ".cache" / "huggingface" / "hub"
        if not cache_root.is_dir():
            return
        for folder in cache_root.glob(f"*{model_name}*"):
            for incomplete in folder.rglob("*.incomplete"):
                try:
                    if incomplete.stat().st_size == 0:
                        incomplete.unlink(missing_ok=True)
                except OSError:
                    pass
    except Exception:
        pass


class LocalWhisperSTT:
    """Non-blocking local CPU speech-to-text using faster-whisper (with background download)."""

    def __init__(self, model_name: str | None = None):
        self.model_name = (model_name or settings.stt_model or "base.en").strip()
        self._model = None
        self._failed = False
        self._download_started = False
        self._lock = threading.Lock()
        self._transcribe_lock = threading.Lock()

    def set_model(self, model_name: str) -> str:
        clean = (model_name or "").strip()
        if not clean:
            raise ValueError("STT model name cannot be empty.")
        with self._lock:
            if clean != self.model_name:
                self.model_name = clean
                self._model = None
                self._failed = False
                self._download_started = False
        self.ensure_ready_nonblocking()
        return self.model_name

    def _start_background_download(self) -> None:
        with self._lock:
            if self._download_started or self._model is not None or self._failed:
                return
            self._download_started = True

        def _worker():
            try:
                os.environ["HF_HUB_DISABLE_XET"] = "1"
                _cleanup_zero_byte_hf_incomplete(self.model_name)
                from faster_whisper import WhisperModel

                loaded = WhisperModel(
                    self.model_name,
                    device="cpu",
                    compute_type="int8",
                    cpu_threads=min(6, max(2, (os.cpu_count() or 4) // 2)),
                )
                with self._lock:
                    self._model = loaded
            except Exception:
                with self._lock:
                    self._failed = True

        threading.Thread(target=_worker, daemon=True, name="brady-whisper-loader").start()

    def ensure_ready_nonblocking(self) -> bool:
        """Load cached model instantly if present; otherwise start background download without blocking."""
        if self._model is not None:
            return True
        if self._failed:
            return False
        try:
            os.environ["HF_HUB_DISABLE_XET"] = "1"
            from faster_whisper import WhisperModel

            with self._lock:
                if self._model is None:
                    self._model = WhisperModel(
                        self.model_name,
                        device="cpu",
                        compute_type="int8",
                        local_files_only=True,
                        cpu_threads=min(6, max(2, (os.cpu_count() or 4) // 2)),
                    )
            return True
        except Exception:
            self._start_background_download()
            return False

    def transcribe_wav(self, wav_bytes: bytes) -> str | None:
        if self._failed or not wav_bytes:
            return None
        if not self.ensure_ready_nonblocking():
            return None
        try:
            import numpy as np

            with wave.open(BytesIO(wav_bytes), "rb") as wf:
                channels = wf.getnchannels()
                sampwidth = wf.getsampwidth()
                rate = wf.getframerate()
                raw = wf.readframes(wf.getnframes())
            if sampwidth != 2 or not raw:
                return None
            arr = np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0
            if channels > 1:
                arr = arr.reshape(-1, channels).mean(axis=1)
            if rate != 16000 and len(arr) > 0:
                x_old = np.linspace(0, 1, len(arr))
                x_new = np.linspace(0, 1, max(1, int(len(arr) * 16000 / rate)))
                arr = np.interp(x_new, x_old, arr).astype(np.float32)

            # Gentle normalization helps quiet laptop mic arrays transcribe accurately without clipping
            rms = float(np.sqrt(np.mean(arr * arr))) if len(arr) else 0.0
            if 0.0005 < rms < 0.04:
                arr = np.clip(arr * min(8.0, 0.08 / rms), -0.98, 0.98).astype(np.float32)

            # Outer WebRTC/WinMM VAD already endpoints speech; use auto language detect on
            # multilingual models (e.g. 'small') so Indian English + Telugu/Hindi code-switching works.
            whisper_lang = "en" if self.model_name.lower().endswith(".en") else None
            with self._transcribe_lock:
                segments, _ = self._model.transcribe(
                    arr,
                    beam_size=2,
                    best_of=2,
                    temperature=0.0,
                    vad_filter=False,
                    condition_on_previous_text=False,
                    no_speech_threshold=0.65,
                    log_prob_threshold=-1.0,
                    compression_ratio_threshold=2.2,
                    language=whisper_lang,
                    initial_prompt=BRADY_WHISPER_INITIAL_PROMPT,
                )
                kept = [
                    seg.text.strip()
                    for seg in segments
                    if seg.text.strip() and getattr(seg, "no_speech_prob", 0.0) < 0.65
                ]
            text = " ".join(kept).strip()
            return redact_secrets(text)
        except Exception:
            return None

    def transcribe_pcm_partial(self, pcm_bytes: bytes, sample_rate: int = 16000) -> str | None:
        """Fast non-blocking partial transcript while the user is still speaking (skips if lock busy)."""
        if self._failed or not pcm_bytes or self._model is None:
            return None
        if not self._transcribe_lock.acquire(blocking=False):
            return None
        try:
            import numpy as np

            # Keep only the latest 4.5s window so live partials stay sub-400ms on laptop CPU
            max_bytes = int(sample_rate * 2 * 4.5)
            raw = pcm_bytes[-max_bytes:] if len(pcm_bytes) > max_bytes else pcm_bytes
            arr = np.frombuffer(raw[: len(raw) - (len(raw) % 2)], dtype=np.int16).astype(np.float32) / 32768.0
            if len(arr) < sample_rate // 4:
                return None
            rms = float(np.sqrt(np.mean(arr * arr)))
            if 0.0005 < rms < 0.04:
                arr = np.clip(arr * min(8.0, 0.08 / rms), -0.98, 0.98).astype(np.float32)
            whisper_lang = "en" if self.model_name.lower().endswith(".en") else None
            segments, _ = self._model.transcribe(
                arr,
                beam_size=1,
                temperature=0.0,
                vad_filter=False,
                condition_on_previous_text=False,
                language=whisper_lang,
                initial_prompt=BRADY_WHISPER_INITIAL_PROMPT,
            )
            kept = [
                seg.text.strip()
                for seg in segments
                if seg.text.strip() and getattr(seg, "no_speech_prob", 0.0) < 0.70
            ]
            return redact_secrets(" ".join(kept).strip()) if kept else None
        except Exception:
            return None
        finally:
            self._transcribe_lock.release()


@dataclass
class VoiceTurnResult:
    """Structured voice interaction result ready for CLI, FastAPI, or Android."""

    turn: AgentTurnResult
    spoken_text: str
    tts_played: bool = False
    timings: dict[str, int] | None = None
    tts_skipped_reason: str | None = None


class VoiceAssistant:
    """Handles multimodal voice input (STT/intent/tools), speaker auth, and natural TTS output."""

    def __init__(
        self,
        brain: BradyBrain,
        speaker: Callable[[str], bool] | None = None,
        recorder: Callable[..., bytes] | None = None,
        speaker_auth: Any | None = None,
        require_speaker_auth: bool | str = False,
        local_stt: LocalWhisperSTT | None = None,
        wake_word: str = "hey brady",
        wake_word_enabled: bool = False,
        follow_up_window_seconds: float = 8.0,
        use_transcript_routing: bool = False,
        enable_fast_router: bool = False,
        local_only: bool = False,
        reply_mode: str = "smart",
    ):
        self.brain = brain
        self.speaker = speaker or TTSEngine()
        self.recorder = recorder or record_microphone_wav
        self.speaker_auth = speaker_auth
        self.require_speaker_auth = require_speaker_auth
        self.local_stt = local_stt
        self.wake_word = wake_word
        self.wake_word_enabled = wake_word_enabled
        self.follow_up_window_seconds = float(follow_up_window_seconds)
        self.use_transcript_routing = use_transcript_routing
        self.enable_fast_router = enable_fast_router
        self.local_only = bool(local_only)
        self.reply_mode = (
            str(reply_mode or "smart").strip().lower()
            if str(reply_mode or "smart").strip().lower() in {"smart", "always", "off"}
            else "smart"
        )
        self._active_until: float = 0.0

    def _is_tts_speaking(self) -> bool:
        return bool(getattr(self.speaker, "is_speaking", False))

    def _should_verify_speaker(self) -> bool:
        if self.speaker_auth is None:
            return False
        if self.require_speaker_auth is True:
            return True
        if isinstance(self.require_speaker_auth, str) and self.require_speaker_auth.lower() == "auto":
            return bool(self.speaker_auth.has_enrolled_profile("owner"))
        return False

    def _verify_audio_speaker_with_score(
        self,
        audio_bytes: bytes,
        emit: Callable[[str], None] | None = None,
        threshold_override: float | None = None,
    ) -> tuple[bool, str, float]:
        if not self._should_verify_speaker():
            return True, "", 1.0
        try:
            if threshold_override is not None:
                try:
                    auth_res = self.speaker_auth.verify_speaker(
                        audio_bytes,
                        label="owner",
                        threshold_override=threshold_override,
                    )
                except TypeError:
                    auth_res = self.speaker_auth.verify_speaker(audio_bytes, label="owner")
            else:
                auth_res = self.speaker_auth.verify_speaker(audio_bytes, label="owner")
        except ValueError as error:
            if emit:
                emit(f"[VOICEPRINT: BLOCKED ({error})]")
            return False, "Could not verify voiceprint from audio; please speak a little longer and clearly.", 0.0

        status_tag = "VERIFIED" if auth_res.verified else "BLOCKED"
        if emit:
            emit(f"[VOICEPRINT: {status_tag} (similarity={auth_res.similarity:.2f})]")
        return bool(auth_res.verified), auth_res.reply_message, float(auth_res.similarity)

    def _confirmation_threshold(self, strict_tool: str | None = None, expected_action: str | None = None) -> float | None:
        """Relax speaker threshold slightly only for short follow-up confirmations on non-power tools."""
        if strict_tool == "power_action" and (expected_action or "").lower() in {"shutdown", "restart"}:
            return None
        if self.speaker_auth is None:
            return None
        try:
            status = self.speaker_auth.get_status("owner")
            base = float(status.get("threshold") or 0.36)
            return max(0.24, round(base - 0.10, 3))
        except Exception:
            return 0.26

    def _verify_audio_speaker(
        self,
        audio_bytes: bytes,
        emit: Callable[[str], None] | None = None,
        threshold_override: float | None = None,
    ) -> tuple[bool, str]:
        ok, msg, _ = self._verify_audio_speaker_with_score(
            audio_bytes, emit=emit, threshold_override=threshold_override
        )
        return ok, msg

    def transcribe_audio(self, audio_bytes: bytes, mime_type: str, use_local_stt: bool = True) -> str:
        clean_mime = self._validate_audio_bytes(audio_bytes, mime_type)
        if use_local_stt and clean_mime == "audio/wav" and self.local_stt is not None:
            local_text = self.local_stt.transcribe_wav(bytes(audio_bytes))
            if local_text:
                return local_text
            if self.local_only:
                return ""
        if self.local_only:
            return ""

        contents = [
            types.Content(
                role="user",
                parts=[
                    types.Part.from_text(
                        text="Transcribe the spoken words accurately in plain text only."
                    ),
                    types.Part.from_bytes(data=bytes(audio_bytes), mime_type=clean_mime),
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
        emit: Callable[[str], None] | None = None,
        route_via_transcript: bool | None = None,
        suppress_low_similarity_noise: bool = False,
        precomputed_transcript: str | None = None,
        precomputed_auth: tuple[bool, str, float] | None = None,
    ) -> VoiceTurnResult:
        clean_mime = self._validate_audio_bytes(audio_bytes, mime_type)
        timings: dict[str, int] = {}

        local_stt_attempted = precomputed_transcript is not None
        local_transcript: str | None = precomputed_transcript
        if clean_mime == "audio/wav" and self.local_stt is not None and precomputed_transcript is None:
            local_stt_attempted = True
            t_stt = time.perf_counter()
            local_transcript = self.local_stt.transcribe_wav(bytes(audio_bytes))
            timings["stt_ms"] = int((time.perf_counter() - t_stt) * 1000)
        if clean_mime == "audio/wav" and (local_stt_attempted or precomputed_transcript is not None):
            if local_transcript == "":
                return VoiceTurnResult(turn=AgentTurnResult(reply=""), spoken_text="", tts_played=False, timings=timings)
            if local_transcript and suppress_low_similarity_noise:
                norm_tx = " ".join(re.sub(r"[^a-z0-9\s]", " ", local_transcript.lower()).split())
                if not norm_tx or len(norm_tx) <= 1 or norm_tx in _WHISPER_HALLUCINATION_PHRASES:
                    return VoiceTurnResult(turn=AgentTurnResult(reply=""), spoken_text="", tts_played=False, timings=timings)
            if local_transcript and self.wake_word_enabled:
                pre_intent = classify_local_voice_intent(
                    local_transcript,
                    wake_word=self.wake_word,
                    require_wake_word=True,
                    follow_up_active=time.monotonic() < self._active_until,
                )
                if pre_intent["handled_locally"] and pre_intent["action"] == "ignore":
                    return VoiceTurnResult(turn=AgentTurnResult(reply=""), spoken_text="", tts_played=False, timings=timings)

        if clean_mime == "audio/wav":
            if precomputed_auth is not None:
                ok, deny_msg, sim_score = precomputed_auth
                timings["auth_ms"] = 0
            else:
                t_auth = time.perf_counter()
                ok, deny_msg, sim_score = self._verify_audio_speaker_with_score(bytes(audio_bytes), emit=emit)
                timings["auth_ms"] = int((time.perf_counter() - t_auth) * 1000)
            if not ok:
                # In live continuous listening, silently drop background room noise/clicks (sim < 0.22)
                if suppress_low_similarity_noise and sim_score < 0.22:
                    return VoiceTurnResult(turn=AgentTurnResult(reply=""), spoken_text="", tts_played=False, timings=timings)
                blocked_turn = AgentTurnResult(reply=deny_msg)
                res_blk = self.finalize_voice_turn(blocked_turn, speak_reply=speak_reply)
                res_blk.timings = timings
                return res_blk

        if self.local_only and clean_mime == "audio/wav" and not local_transcript:
            if emit:
                emit("[STT] Local Whisper not ready or returned empty audio (offline mode).")
            return VoiceTurnResult(turn=AgentTurnResult(reply=""), spoken_text="", tts_played=False, timings=timings)

        use_transcript = self.use_transcript_routing if route_via_transcript is None else route_via_transcript
        if clean_mime == "audio/wav" and (self.local_stt is not None or use_transcript):
            transcript = local_transcript
            if transcript is None and use_transcript and not self.local_only:
                t_stt2 = time.perf_counter()
                transcript = self.transcribe_audio(
                    bytes(audio_bytes),
                    clean_mime,
                    use_local_stt=not local_stt_attempted,
                )
                timings["stt_ms"] = int((time.perf_counter() - t_stt2) * 1000)
            if transcript == "" or transcript is None:
                return VoiceTurnResult(turn=AgentTurnResult(reply=""), spoken_text="", tts_played=False, timings=timings)
            if transcript:
                if emit:
                    emit(f"[Heard] {transcript}")
                intent = classify_local_voice_intent(
                    transcript,
                    wake_word=self.wake_word,
                    require_wake_word=self.wake_word_enabled,
                    follow_up_active=time.monotonic() < self._active_until,
                )
                if intent["handled_locally"]:
                    act = intent["action"]
                    if act == "ignore":
                        return VoiceTurnResult(turn=AgentTurnResult(reply=""), spoken_text="", tts_played=False, timings=timings)
                    if act == "wake_only":
                        self._active_until = time.monotonic() + self.follow_up_window_seconds
                        # In always-on mode (no wake word required), don't mute mic by speaking "Yes, I'm listening"
                        if not self.wake_word_enabled:
                            if emit:
                                emit("[Wake] Ready — listening.")
                            return VoiceTurnResult(turn=AgentTurnResult(reply=""), spoken_text="", tts_played=False, timings=timings)
                        r_wake = self.finalize_voice_turn(
                            AgentTurnResult(reply=intent["reply"]),
                            speak_reply=speak_reply,
                        )
                        r_wake.timings = timings
                        return r_wake
                    if act == "stop_assistant":
                        self._active_until = 0.0
                        stop_turn = AgentTurnResult(
                            reply=intent["reply"],
                            tool_events=[{
                                "tool": "assistant_control",
                                "args": {"action": "stop"},
                                "result": {"success": True, "result": {"stop_listening": True}},
                            }],
                        )
                        r_stop = self.finalize_voice_turn(stop_turn, speak_reply=speak_reply)
                        r_stop.timings = timings
                        return r_stop

                self._active_until = time.monotonic() + self.follow_up_window_seconds
                if self.enable_fast_router:
                    from intelligence.fast_router import FastLocalRouter

                    t_fast = time.perf_counter()
                    fast_turn = FastLocalRouter(self.brain).try_execute(intent["command"])
                    if fast_turn is not None:
                        timings["llm_ms"] = int((time.perf_counter() - t_fast) * 1000)
                        if emit:
                            emit("[FAST ROUTER] Executed locally (<50ms).")
                        r_fast = self.finalize_voice_turn(fast_turn, speak_reply=speak_reply)
                        r_fast.timings = timings
                        return r_fast
                t_llm = time.perf_counter()
                turn = self.brain.chat(intent["command"])
                timings["llm_ms"] = int((time.perf_counter() - t_llm) * 1000)
                r_turn = self.finalize_voice_turn(turn, speak_reply=speak_reply)
                r_turn.timings = timings
                return r_turn

        t_llm = time.perf_counter()
        turn = self.brain.chat_with_media(
            user_message=prompt_hint,
            media_bytes=bytes(audio_bytes),
            mime_type=clean_mime,
        )
        timings["llm_ms"] = int((time.perf_counter() - t_llm) * 1000)
        r_media = self.finalize_voice_turn(turn, speak_reply=speak_reply)
        r_media.timings = timings
        return r_media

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

    def handle_microphone(
        self,
        duration_seconds: float | None = None,
        wait_for_stop: Callable[[], None] | None = None,
        speak_reply: bool = True,
    ) -> VoiceTurnResult:
        """Record live audio from the microphone and process it as a Brady voice turn."""
        audio_bytes = self.recorder(
            duration_seconds=duration_seconds,
            wait_for_stop=wait_for_stop,
        )
        return self.handle_voice_bytes(
            audio_bytes=audio_bytes,
            mime_type="audio/wav",
            speak_reply=speak_reply,
        )

    def finalize_voice_turn(
        self,
        turn: AgentTurnResult,
        speak_reply: bool = True,
        reply_mode: str | None = None,
    ) -> VoiceTurnResult:
        spoken_text = redact_secrets(turn.reply)
        if turn.approval_request is not None:
            req = turn.approval_request
            if req.tool == "power_action":
                action = str(req.args.get("action", "power action")).lower()
                delay = int(req.args.get("delay_seconds", 30))
                if action in {"shutdown", "restart"}:
                    spoken_text = (
                        f"Warning: This will {action} your Windows PC in {delay} seconds. "
                        f"Say confirm {action} to proceed, or no to cancel."
                    )
                else:
                    spoken_text = (
                        f"Permission needed to {action} your Windows PC. "
                        "Please say yes or no."
                    )
            else:
                try:
                    from core.ux_narrator import narrate_approval

                    friendly = narrate_approval(req.tool, req.args, req.reason).get("title") or req.tool
                except Exception:
                    friendly = req.tool.replace("_", " ")
                spoken_text = f"Need your OK: {friendly} Say yes or no."
        eff_mode = self.reply_mode if reply_mode is None else reply_mode
        should_speak, skip_reason = should_speak_turn(
            turn,
            speak_replies=bool(speak_reply and spoken_text),
            reply_mode=eff_mode,
        )
        played = False
        if should_speak and spoken_text:
            played = bool(self.speaker(spoken_text))
        return VoiceTurnResult(
            turn=turn,
            spoken_text=spoken_text,
            tts_played=played,
            tts_skipped_reason=None if should_speak else skip_reason,
        )

    @staticmethod
    def _turn_requested_stop(turn: AgentTurnResult) -> bool:
        for ev in turn.tool_events:
            res = ev.get("result", {})
            if isinstance(res, dict):
                if res.get("stop_listening") is True:
                    return True
                inner = res.get("result", {})
                if isinstance(inner, dict) and inner.get("stop_listening") is True:
                    return True
        return False

    def run_live_conversation(
        self,
        vad_recorder: Callable[[], bytes | None] | None = None,
        max_turns: int | None = None,
        on_status: Callable[[str], None] | None = None,
        on_turn: Callable[[VoiceTurnResult], None] | None = None,
        post_tts_cooldown: float = 0.2,
    ) -> int:
        """
        Hands-free continuous voice conversation loop:
        listen -> speaker verify -> local STT/stop check -> Gemini tools -> spoken approval -> TTS reply.
        Returns the number of completed voice turns.
        """
        barge_fn = getattr(self.speaker, "stop", None)
        listen_fn = vad_recorder or (
            lambda: record_vad_utterance_wav(
                is_tts_speaking=self._is_tts_speaking,
                on_barge_in=barge_fn if callable(barge_fn) else None,
            )
        )
        emit = on_status or print
        completed_turns = 0

        if self.wake_word_enabled:
            emit("\n[LIVE VOICE] Wake-word mode active. Say 'Hey Brady' + command, or 'stop listening' / Esc / Q / Ctrl+C to stop.")
        else:
            emit("\n[LIVE VOICE] Continuous always-listening active (no wake word needed). Say 'stop listening' or press Esc / Q / Ctrl+C to stop.")

        while max_turns is None or completed_turns < max_turns:
            if _check_console_abort_key():
                raise KeyboardInterrupt("Live voice stopped by user keypress.")
            emit("\n[Listening...]")
            audio_bytes = listen_fn()
            if not audio_bytes:
                continue

            try:
                res = self.handle_voice_bytes(
                    audio_bytes,
                    "audio/wav",
                    speak_reply=False,
                    emit=emit,
                    suppress_low_similarity_noise=True,
                )
                turn = res.turn

                if not turn.reply and not turn.tool_events and turn.approval_request is None:
                    continue

                while turn.approval_request is not None:
                    req = turn.approval_request
                    emit(f"\n[APPROVAL REQUIRED] Tool: {req.tool} | Args: {req.args}")
                    self.finalize_voice_turn(turn, speak_reply=True)

                    approved = False
                    expected_action = str(req.args.get("action", "")).lower() if req.tool == "power_action" else None
                    for attempt in range(2):
                        emit("[Listening for confirmation...]")
                        confirm_audio = listen_fn()
                        if not confirm_audio:
                            continue
                        ok_confirm, deny_confirm = self._verify_audio_speaker(confirm_audio, emit=emit)
                        if not ok_confirm:
                            if deny_confirm:
                                self.speaker(deny_confirm)
                            continue
                        spoken_choice = self.transcribe_audio(confirm_audio, "audio/wav")
                        emit(f"[Heard Confirmation] {spoken_choice}")
                        confirm_intent = classify_local_voice_intent(
                            spoken_choice,
                            wake_word=self.wake_word,
                            require_wake_word=False,
                        )
                        if confirm_intent.get("action") == "stop_assistant":
                            self.brain.cancel_pending_tool()
                            self._active_until = 0.0
                            emit("[LIVE VOICE] Voice mode stopped cleanly.")
                            return completed_turns
                        parsed = parse_spoken_approval(
                            spoken_choice,
                            strict_tool=req.tool,
                            expected_action=expected_action,
                        )
                        if parsed is not None:
                            approved = parsed
                            break
                        if attempt == 0:
                            if req.tool == "power_action" and expected_action in {"shutdown", "restart"}:
                                self.speaker(f"Say confirm {expected_action} to proceed, or no to cancel.")
                            else:
                                self.speaker("Please say yes to approve or no to cancel.")

                    turn = self.brain.resolve_pending_tool(approved=approved)

                final_res = self.finalize_voice_turn(turn, speak_reply=True)
                if on_turn is not None:
                    on_turn(final_res)
                else:
                    for event in turn.tool_events:
                        emit(f"\n[TOOL SELECTED] {event['tool']}")
                        emit(f"[TOOL RESULT] {event['result']}")
                    emit(f"\nBrady: {final_res.spoken_text}")

                completed_turns += 1
                if self._turn_requested_stop(turn):
                    emit("[LIVE VOICE] Voice mode stopped cleanly.")
                    break
                if self._active_until > 0:
                    self._active_until = time.monotonic() + self.follow_up_window_seconds
            except (KeyboardInterrupt, EOFError):
                self.brain.cancel_pending_tool()
                raise
            except Exception as error:
                self.brain.cancel_pending_tool()
                emit(f"\n[VOICE ERROR] {redact_secrets(str(error))}")
                self.speaker("Sorry, something went wrong. Please try again.")

            if post_tts_cooldown > 0:
                time.sleep(post_tts_cooldown)

        return completed_turns
