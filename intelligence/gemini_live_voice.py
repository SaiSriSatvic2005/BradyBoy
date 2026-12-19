import asyncio
import math
import queue
import struct
import threading
import time
from typing import Any, Callable

from google import genai
from google.genai import types

import re
from config.prompts import build_system_prompt
from config.settings import settings
from core.safety import redact_secrets
from intelligence.voice import classify_local_voice_intent
from memory.repositories import SessionRepository


DEFAULT_GEMINI_LIVE_MODEL = "gemini-3.1-flash-live-preview"
_LIVE_STREAM_STOP_RE = re.compile(
    r"\b(?:"
    r"stop listening|pause listening|stop live|end live|turn off mic|turn off the mic|"
    r"stop the mic|mute mic|brady stop|stop brady|brady shutdown|brady shut down|"
    r"shutdown brady|shut down brady|you can stop here brady|stop here brady"
    r")\b",
    re.IGNORECASE,
)


def _pcm_rms(chunk: bytes) -> float:
    n_samples = len(chunk) // 2
    if n_samples <= 0:
        return 0.0
    samples = struct.unpack(f"<{n_samples}h", chunk[: n_samples * 2])
    return math.sqrt(sum(s * s for s in samples) / n_samples) / 32768.0


class _SoundDeviceSpeakerStream:
    """Thread-safe 24kHz PCM streaming audio player supporting instant barge-in clear."""

    def __init__(self, sample_rate: int = 24000):
        self.sample_rate = sample_rate
        self._queue: queue.Queue[bytes | None] = queue.Queue(maxsize=256)
        self._stop = threading.Event()
        self._speaking = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True, name="brady-live-spk")
        self._thread.start()

    @property
    def is_speaking(self) -> bool:
        return self._speaking.is_set()

    def write(self, pcm_bytes: bytes) -> None:
        if not pcm_bytes or self._stop.is_set():
            return
        self._speaking.set()
        try:
            self._queue.put_nowait(pcm_bytes)
        except queue.Full:
            pass

    def clear(self) -> None:
        while True:
            try:
                self._queue.get_nowait()
            except queue.Empty:
                break
        self._speaking.clear()

    def close(self) -> None:
        self._stop.set()
        self.clear()
        try:
            self._queue.put_nowait(None)
        except queue.Full:
            pass
        if self._thread.is_alive():
            self._thread.join(timeout=1.5)

    def _run(self) -> None:
        try:
            import sounddevice as sd

            with sd.RawOutputStream(
                samplerate=self.sample_rate,
                channels=1,
                dtype="int16",
                blocksize=2400,
            ) as stream:
                while not self._stop.is_set():
                    try:
                        chunk = self._queue.get(timeout=0.1)
                    except queue.Empty:
                        self._speaking.clear()
                        continue
                    if chunk is None or self._stop.is_set():
                        break
                    self._speaking.set()
                    stream.write(chunk)
        except Exception:
            self._speaking.clear()


class GeminiLiveVoiceSession:
    """
    Real-time bidirectional Gemini Live API (bidiGenerateContent) audio voice session.
    Streams 16kHz mic PCM up and plays 24kHz Gemini native audio down with live tool execution.
    """

    def __init__(
        self,
        brain: Any,
        api_key: str | None = None,
        model: str | None = None,
        on_event: Callable[[dict[str, Any]], None] | None = None,
        client: Any | None = None,
        wake_word_enabled: bool = True,
    ):
        self.brain = brain
        self.api_key = settings.gemini_api_key if api_key is None else api_key
        self.model = (model or settings.gemini_live_model or DEFAULT_GEMINI_LIVE_MODEL).strip()
        self.on_event = on_event or (lambda _ev: None)
        self.wake_word_enabled = bool(wake_word_enabled)
        self._injected_client = client
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._running = False
        self._speaker: _SoundDeviceSpeakerStream | None = None

    @property
    def is_running(self) -> bool:
        return bool(self._running and self._thread is not None and self._thread.is_alive())

    def _build_client(self):
        if self._injected_client is not None:
            return self._injected_client
        if not self.api_key:
            raise ValueError("GEMINI_API_KEY is missing. Set it in your .env file.")
        return genai.Client(api_key=self.api_key, http_options={"api_version": "v1alpha"})

    def _build_config(self) -> types.LiveConnectConfig:
        memory_summary = ""
        try:
            memory_summary = self.brain.context_builder.build("")
        except Exception:
            memory_summary = ""
        sys_instruction = build_system_prompt(memory_summary)
        if self.wake_word_enabled:
            sys_instruction += (
                "\n\nLIVE VOICE WAKE RULE: Only respond or call tools when the speaker explicitly "
                "addresses 'Brady' (e.g. 'Hey Brady...', 'Brady,...', or '..., Brady'). "
                "Stay completely silent and do NOT call tools for background conversations, side-talk, or media audio. "
                "If the speaker says to stop/mute/sleep/shut down Brady (without targeting the PC), "
                "immediately call assistant_control(action='stop')."
            )
        else:
            sys_instruction += (
                "\n\nLIVE VOICE STOP RULE: Ignore casual background conversations not directed at you. "
                "If the speaker says to stop/mute/sleep/shut down Brady (without targeting the PC), "
                "immediately call assistant_control(action='stop')."
            )
        return types.LiveConnectConfig(
            response_modalities=[types.Modality.AUDIO],
            system_instruction=sys_instruction,
            tools=self.brain.registry.to_gemini_tools(),
            input_audio_transcription=types.AudioTranscriptionConfig(),
            output_audio_transcription=types.AudioTranscriptionConfig(),
        )

    def _trigger_voice_stop(self, speaker: Any, heard: str = "") -> None:
        self._stop_event.set()
        if speaker is not None:
            speaker.clear()
        self.on_event({
            "type": "voice_status",
            "message": f"Live listening stopped{' (' + heard + ')' if heard else ''}.",
            "live_running": False,
        })

    async def handle_server_message(
        self,
        session: Any,
        msg: Any,
        speaker: Any,
        transcripts: dict[str, Any],
    ) -> None:
        """Process one LiveServerMessage cleanly (audio chunks, transcriptions, barge-in, tool calls)."""
        sc = getattr(msg, "server_content", None)
        if sc is not None:
            if getattr(sc, "interrupted", False):
                if speaker is not None:
                    speaker.clear()
                transcripts["reply_parts"].clear()

            in_tx = getattr(sc, "input_transcription", None)
            if in_tx and getattr(in_tx, "text", None):
                transcripts["heard_parts"].append(str(in_tx.text))
                partial = "".join(transcripts["heard_parts"]).strip()
                norm_partial = " ".join("".join(ch if ch.isalnum() or ch.isspace() else " " for ch in partial.lower()).split())
                if norm_partial and not any(t in norm_partial.split() for t in ("pc", "computer", "laptop", "desktop", "machine", "windows", "system")):
                    if _LIVE_STREAM_STOP_RE.search(norm_partial):
                        self._trigger_voice_stop(speaker, heard=redact_secrets(partial))
                        return

            out_tx = getattr(sc, "output_transcription", None)
            if out_tx and getattr(out_tx, "text", None):
                transcripts["reply_parts"].append(str(out_tx.text))

            model_turn = getattr(sc, "model_turn", None)
            if model_turn and getattr(model_turn, "parts", None):
                for part in model_turn.parts:
                    inline = getattr(part, "inline_data", None)
                    if inline and getattr(inline, "data", None) and speaker is not None:
                        if transcripts.get("first_audio_at") is None and transcripts.get("turn_started_at"):
                            transcripts["first_audio_at"] = time.perf_counter()
                        speaker.write(bytes(inline.data))

            if getattr(sc, "turn_complete", False):
                heard = redact_secrets("".join(transcripts["heard_parts"]).strip())
                reply = redact_secrets("".join(transcripts["reply_parts"]).strip())
                started = transcripts.get("turn_started_at")
                first_audio = transcripts.get("first_audio_at")
                latency_ms = (
                    int((first_audio - started) * 1000)
                    if (started and first_audio and first_audio >= started)
                    else None
                )
                transcripts["heard_parts"].clear()
                transcripts["reply_parts"].clear()
                transcripts["turn_started_at"] = None
                transcripts["first_audio_at"] = None
                tool_events = list(transcripts["tool_events"])
                transcripts["tool_events"].clear()
                if heard or reply or tool_events:
                    try:
                        sid = getattr(self.brain, "session_id", None)
                        if sid and heard:
                            SessionRepository.append_message(sid, "user", heard)
                        if sid and reply:
                            SessionRepository.append_message(sid, "model", reply)
                    except Exception:
                        pass
                    ev: dict[str, Any] = {
                        "type": "voice_turn",
                        "heard": heard,
                        "reply": reply,
                        "spoken_text": reply,
                        "tool_events": tool_events,
                        "route": "gemini_live",
                        "model": self.model,
                    }
                    if latency_ms is not None:
                        ev["latency_ms"] = latency_ms
                    self.on_event(ev)
                    if heard:
                        stop_check = classify_local_voice_intent(heard, require_wake_word=False)
                        if stop_check.get("action") == "stop_assistant":
                            self._trigger_voice_stop(speaker, heard=heard)
                            return

        tool_call = getattr(msg, "tool_call", None)
        if tool_call and getattr(tool_call, "function_calls", None):
            responses: list[types.FunctionResponse] = []
            should_stop = False
            for call in tool_call.function_calls:
                raw_args = dict(getattr(call, "args", None) or {})
                result = self.brain.executor.execute(call.name, raw_args, approved=False)
                transcripts["tool_events"].append({
                    "tool": call.name,
                    "args": raw_args,
                    "result": result,
                })
                inner_res = result.get("result") if isinstance(result, dict) else None
                if (
                    isinstance(result, dict) and result.get("stop_listening") is True
                ) or (
                    isinstance(inner_res, dict) and inner_res.get("stop_listening") is True
                ):
                    should_stop = True
                if result.get("approval_required"):
                    self.on_event({
                        "type": "voice_status",
                        "message": f"Confirmation needed for {call.name}: {result.get('reason', '')}",
                    })
                    result = {
                        "success": False,
                        "approval_required": True,
                        "message": (
                            f"Running {call.name} requires explicit confirmation from the user in chat/UI. "
                            "Ask them to approve or say which non-sensitive action to take."
                        ),
                    }
                responses.append(
                    types.FunctionResponse(
                        id=getattr(call, "id", None),
                        name=call.name,
                        response=result,
                    )
                )
            await session.send_tool_response(function_responses=responses)
            if should_stop:
                self._trigger_voice_stop(speaker)

    async def _run_async(self) -> None:
        import sounddevice as sd

        client = self._build_client()
        config = self._build_config()
        speaker = _SoundDeviceSpeakerStream(sample_rate=24000)
        self._speaker = speaker
        transcripts: dict[str, Any] = {
            "heard_parts": [],
            "reply_parts": [],
            "tool_events": [],
            "turn_started_at": None,
            "first_audio_at": None,
        }

        pcm_queue: queue.Queue[bytes] = queue.Queue(maxsize=64)

        def _mic_callback(indata, _frames, _time_info, _status) -> None:
            if not self._stop_event.is_set():
                raw = bytes(indata)
                # Suppress gentle speaker echo while Brady talks, while still allowing loud barge-in
                if speaker.is_speaking and _pcm_rms(raw) < 0.055:
                    return
                try:
                    pcm_queue.put_nowait(raw)
                except queue.Full:
                    pass

        try:
            self.on_event({
                "type": "voice_status",
                "message": f"Gemini Live streaming ({self.model})...",
                "live_running": True,
            })
            async with client.aio.live.connect(model=self.model, config=config) as session:
                with sd.RawInputStream(
                    samplerate=16000,
                    channels=1,
                    dtype="int16",
                    blocksize=1600,
                    callback=_mic_callback,
                ):
                    async def _sender() -> None:
                        while not self._stop_event.is_set():
                            try:
                                chunk = pcm_queue.get_nowait()
                            except queue.Empty:
                                await asyncio.sleep(0.02)
                                continue
                            if _pcm_rms(chunk) >= 0.012:
                                transcripts["turn_started_at"] = time.perf_counter()
                                transcripts["first_audio_at"] = None
                            await session.send_realtime_input(
                                audio=types.Blob(data=chunk, mime_type="audio/pcm;rate=16000")
                            )

                    async def _receiver() -> None:
                        async for msg in session.receive():
                            if self._stop_event.is_set():
                                break
                            await self.handle_server_message(session, msg, speaker, transcripts)

                    send_task = asyncio.create_task(_sender())
                    recv_task = asyncio.create_task(_receiver())
                    try:
                        await asyncio.wait(
                            [send_task, recv_task],
                            return_when=asyncio.FIRST_COMPLETED,
                        )
                    finally:
                        self._stop_event.set()
                        send_task.cancel()
                        recv_task.cancel()
        except Exception as err:
            self.on_event({
                "type": "voice_status",
                "message": f"Gemini Live error: {redact_secrets(str(err))}",
                "live_running": False,
            })
        finally:
            self._running = False
            speaker.close()
            self._speaker = None
            self.on_event({
                "type": "voice_status",
                "message": "Gemini Live stopped.",
                "live_running": False,
            })

    def start(self) -> None:
        if self.is_running:
            return
        self._stop_event.clear()
        self._running = True
        self._thread = threading.Thread(
            target=lambda: asyncio.run(self._run_async()),
            daemon=True,
            name="brady-gemini-live",
        )
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        self._running = False
        if self._speaker is not None:
            self._speaker.clear()
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=2.5)
