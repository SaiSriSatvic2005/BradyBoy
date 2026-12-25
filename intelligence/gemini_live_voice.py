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
from core.tool_packs import select_cloud_tool_names
from intelligence.voice import classify_active_task_voice_command, classify_local_voice_intent
from memory.repositories import SessionRepository


DEFAULT_GEMINI_LIVE_MODEL = "gemini-3.1-flash-live-preview"
_LIVE_STREAM_STOP_RE = re.compile(
    r"^(?:hey\s+brady[,\s]+)?"
    r"(?:stop listening|pause listening|stop live|end live|turn off mic|turn off the mic|"
    r"stop the mic|mute mic|brady stop|stop brady|brady shutdown|brady shut down|"
    r"shutdown brady|shut down brady|you can stop here brady|stop here brady)[.!? ]*$",
    re.IGNORECASE,
)


def _pcm_rms(chunk: bytes) -> float:
    n_samples = len(chunk) // 2
    if n_samples <= 0:
        return 0.0
    try:
        import numpy as np

        arr = np.frombuffer(chunk[: n_samples * 2], dtype=np.int16).astype(np.float32)
        return float(np.sqrt(np.mean(arr * arr)) / 32768.0)
    except Exception:
        samples = struct.unpack(f"<{n_samples}h", chunk[: n_samples * 2])
        return math.sqrt(sum(s * s for s in samples) / n_samples) / 32768.0


class _SoundDeviceSpeakerStream:
    """Thread-safe 24kHz PCM streaming audio player with jitter-safe hangover & instant barge-in clear."""

    def __init__(self, sample_rate: int = 24000, speaking_hangover_s: float = 0.45):
        self.sample_rate = sample_rate
        self.speaking_hangover_s = max(0.1, float(speaking_hangover_s))
        self._queue: queue.Queue[bytes | None] = queue.Queue(maxsize=512)
        self._stop = threading.Event()
        self._speaking = threading.Event()
        self._last_audio_at = 0.0
        self._thread = threading.Thread(target=self._run, daemon=True, name="brady-live-spk")
        self._thread.start()

    @property
    def is_speaking(self) -> bool:
        if self._speaking.is_set():
            return True
        return (time.monotonic() - self._last_audio_at) < self.speaking_hangover_s

    def write(self, pcm_bytes: bytes) -> None:
        if not pcm_bytes or self._stop.is_set():
            return
        self._last_audio_at = time.monotonic()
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
        self._last_audio_at = 0.0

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
                        chunk = self._queue.get(timeout=0.25)
                    except queue.Empty:
                        if (time.monotonic() - self._last_audio_at) >= self.speaking_hangover_s:
                            self._speaking.clear()
                        continue
                    if chunk is None or self._stop.is_set():
                        break
                    self._last_audio_at = time.monotonic()
                    self._speaking.set()
                    stream.write(chunk)
        except Exception:
            self._speaking.clear()


def _snapshot_desktop_state(max_windows: int = 10) -> dict[str, Any]:
    """Capture a lightweight (<15ms) live desktop state snapshot for continuous context awareness."""
    state: dict[str, Any] = {"active_window": "", "open_windows": []}
    try:
        from tools.computer_tools import get_active_window_title

        state["active_window"] = get_active_window_title() or ""
    except Exception:
        pass
    try:
        from tools.window_tools import WindowToolkit

        wins = WindowToolkit().list_open_windows()
        names: list[str] = []
        for w in wins[:max_windows]:
            title = str(w.get("title") or "").strip()
            proc = str(w.get("process_name") or "").strip()
            if title and title.lower() != "program manager":
                names.append(f"{title} ({proc})" if proc else title)
        state["open_windows"] = names
    except Exception:
        pass
    return state


def _available_live_tool_names(brain: Any) -> set[str]:
    """Filter out Playwright browser_* tools when Playwright isn't installed so Live never wastes turns on them."""
    import importlib.util

    all_names = set(getattr(brain.registry, "_tools", {}).keys())
    live_browser = getattr(brain, "live_browser", None)
    has_pw = (live_browser is not None and getattr(live_browser, "_driver", None) is not None) or (
        importlib.util.find_spec("playwright") is not None
    )
    if not has_pw:
        all_names -= {
            "browser_navigate", "browser_click", "browser_type",
            "browser_press_key", "browser_read_page", "browser_fill_form_batch",
        }
    return all_names


_STATE_MUTATING_TOOLS = frozenset({
    "open_application", "open_url_in_browser", "focus_window", "window_action",
    "snap_window", "tile_windows", "visual_click", "ui_click", "ui_type",
    "gui_click", "gui_hotkey", "navigate_menu_path", "paint_open",
    "paint_generate_art", "paint_trace_reference",
    "switch_browser_tab", "close_browser_tab", "cdp_click_text",
})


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
        enable_screen_stream: bool = False,
        enable_speculative_focus: bool = True,
        voice_reply_mode: str = "smart",
    ):
        self.brain = brain
        self.api_key = settings.gemini_api_key if api_key is None else api_key
        self.model = (model or settings.gemini_live_model or DEFAULT_GEMINI_LIVE_MODEL).strip()
        self.on_event = on_event or (lambda _ev: None)
        self.wake_word_enabled = bool(wake_word_enabled)
        self.enable_screen_stream = bool(enable_screen_stream)
        self.voice_reply_mode = (
            str(voice_reply_mode or "smart").strip().lower()
            if str(voice_reply_mode or "smart").strip().lower() in {"smart", "always", "off"}
            else "smart"
        )
        self._injected_client = client
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._running = False
        self._speaker: _SoundDeviceSpeakerStream | None = None
        self._active_tool_tasks: set[asyncio.Task[Any]] = set()
        self._tool_events_lock = threading.Lock()
        self._resume_handle: str | None = None
        self._go_away_seen = False
        self._frame_stream = None
        self._speculative = None
        if enable_speculative_focus:
            from intelligence.speculative_router import SpeculativePreExecutor

            def _safe_spec_launch(app_target: str) -> None:
                if hasattr(self.brain, "executor"):
                    self.brain.executor.execute("open_application", {"app_name": app_target}, approved=False)

            self._speculative = SpeculativePreExecutor(launcher=_safe_spec_launch)

    def set_screen_stream(self, enabled: bool) -> None:
        self.enable_screen_stream = bool(enabled)
        if not self.enable_screen_stream and self._frame_stream is not None:
            self._frame_stream.stop()
            self._frame_stream = None

    @property
    def is_running(self) -> bool:
        return bool(self._running and self._thread is not None and self._thread.is_alive())

    def _build_client(self):
        if self._injected_client is not None:
            return self._injected_client
        if not self.api_key:
            raise ValueError("GEMINI_API_KEY is missing. Set it in your .env file.")
        return genai.Client(api_key=self.api_key, http_options={"api_version": "v1alpha"})

    def _build_config(self, pack_hint: str | None = None) -> types.LiveConnectConfig:
        memory_summary = ""
        try:
            memory_summary = self.brain.context_builder.build("")
        except Exception:
            memory_summary = ""
        sys_instruction = build_system_prompt(memory_summary)
        sys_instruction += (
            "\n\nSPEECH & ACCENT UNDERSTANDING: The user speaks natural Indian English and may occasionally "
            "mix Telugu or Hindi words or casual phrasing (code-switching). Interpret intent accurately as "
            "spoken without asking them to repeat unnecessarily; respond naturally in clear English unless "
            "the user asks to reply in Telugu or Hindi."
        )
        snap = _snapshot_desktop_state(max_windows=8)
        if snap["active_window"] or snap["open_windows"]:
            sys_instruction += (
                "\n\nCURRENT DESKTOP STATE (keep updating from tool responses):\n"
                f"- Active window: {snap['active_window'] or 'Unknown'}\n"
                f"- Open windows: {', '.join(snap['open_windows']) or 'None'}\n"
                "- Never call open_application again for an app already listed above — focus it instead!"
            )
        if self.voice_reply_mode == "smart":
            sys_instruction += (
                "\n\nACTION-SILENT LIVE MODE (CRITICAL): When executing visible desktop, browser, window, "
                "click, typing, scroll, hotkey, volume, brightness, file, or MS Paint actions that succeed, "
                "stay COMPLETELY SILENT once the tool completes — do NOT narrate or confirm actions the user "
                "can already see on screen. Only speak aloud briefly when: (1) answering a question or reading "
                "information back, (2) a step fails or is blocked, or (3) you need explicit user approval."
            )
        elif self.voice_reply_mode == "off":
            sys_instruction += "\n\nSILENT MODE: Execute tools immediately without speaking aloud."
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
        avail_names = _available_live_tool_names(self.brain)
        subset = select_cloud_tool_names(list(avail_names), pack_hint) if pack_hint else avail_names
        live_tools = self.brain.registry.to_gemini_tools(subset_names=subset)
        try:
            in_tx_cfg = types.AudioTranscriptionConfig(
                language_codes=["en-IN"],
                language_hints=["en-IN", "en-US", "te-IN", "hi-IN"],
                custom_vocabulary=[
                    "Brady", "Hey Brady", "Brave", "Chrome", "Edge", "YouTube",
                    "Instagram", "Gmail", "WhatsApp", "VS Code", "Paint", "AI Journey",
                    "pause", "play", "close tab", "switch tab", "new tab",
                ],
            )
        except Exception:
            in_tx_cfg = types.AudioTranscriptionConfig()
        cfg_kwargs: dict[str, Any] = {
            "response_modalities": [types.Modality.AUDIO],
            "system_instruction": sys_instruction,
            "tools": live_tools,
            "input_audio_transcription": in_tx_cfg,
            "output_audio_transcription": types.AudioTranscriptionConfig(),
        }
        if hasattr(types, "ContextWindowCompressionConfig") and hasattr(types, "SlidingWindow"):
            cfg_kwargs["context_window_compression"] = types.ContextWindowCompressionConfig(
                sliding_window=types.SlidingWindow()
            )
        if self._resume_handle and hasattr(types, "SessionResumptionConfig"):
            cfg_kwargs["session_resumption"] = types.SessionResumptionConfig(handle=self._resume_handle)
        return types.LiveConnectConfig(**cfg_kwargs)

    def interrupt_active_task(self, reason: str = "Stopped by user.") -> None:
        """Immediately interrupt any ongoing tool execution while keeping Gemini Live streaming open."""
        if self._speaker is not None:
            self._speaker.clear()
        if hasattr(self.brain, "interrupt"):
            try:
                self.brain.interrupt(reason=reason)
            except Exception:
                pass
        self.on_event({
            "type": "turn_interrupted",
            "message": reason,
            "clear_approval": True,
        })

    def _trigger_voice_stop(self, speaker: Any, heard: str = "") -> None:
        self._stop_event.set()
        if hasattr(self.brain, "interrupt"):
            try:
                self.brain.interrupt(reason="Stopped by user.")
            except Exception:
                pass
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
        """Process one LiveServerMessage cleanly (audio chunks, transcriptions, barge-in, resume handle, tool calls)."""
        resumption = getattr(msg, "session_resumption_update", None)
        if resumption is not None and getattr(resumption, "resumable", False):
            new_handle = getattr(resumption, "new_handle", None)
            if new_handle:
                self._resume_handle = str(new_handle)
        if getattr(msg, "go_away", None) is not None:
            self._go_away_seen = True
            self.on_event({"type": "voice_status", "message": "Refreshing live connection…"})

        sc = getattr(msg, "server_content", None)
        if sc is not None:
            if getattr(sc, "interrupted", False):
                if speaker is not None:
                    speaker.clear()
                partial_reply = redact_secrets("".join(transcripts["reply_parts"]).strip())
                partial_heard = redact_secrets("".join(transcripts["heard_parts"]).strip())
                if partial_reply and partial_reply.lower() != "function":
                    self.on_event({
                        "type": "voice_turn",
                        "turn_id": transcripts.get("turn_id") or None,
                        "heard": partial_heard,
                        "reply": partial_reply + "…",
                        "spoken_text": partial_reply,
                        "tool_events": [],
                        "route": "gemini_live",
                        "model": self.model,
                        "interrupted": True,
                    })
                transcripts["reply_parts"].clear()
                transcripts["turn_id"] = None

            in_tx = getattr(sc, "input_transcription", None)
            if in_tx and getattr(in_tx, "text", None):
                transcripts["heard_parts"].append(str(in_tx.text))
                partial = "".join(transcripts["heard_parts"]).strip()
                if partial:
                    self.on_event({"type": "voice_partial", "text": redact_secrets(partial)})
                if self._speculative is not None and not self._active_tool_tasks:
                    spec_hit = self._speculative.on_partial_transcript(partial)
                    if spec_hit:
                        self.on_event({"type": "voice_status", "message": f"Starting early: opening {spec_hit}…"})
                norm_partial = " ".join("".join(ch if ch.isalnum() or ch.isspace() else " " for ch in partial.lower()).split())
                if norm_partial and not any(t in norm_partial.split() for t in ("pc", "computer", "laptop", "desktop", "machine", "windows", "system")):
                    if _LIVE_STREAM_STOP_RE.search(norm_partial):
                        self._trigger_voice_stop(speaker, heard=redact_secrets(partial))
                        return
                    if self._active_tool_tasks:
                        active_cls = classify_active_task_voice_command(partial)
                        if active_cls.get("action") == "stop_task":
                            transcripts["heard_parts"].clear()
                            self.interrupt_active_task(reason=f"Stopped task ({redact_secrets(partial)}).")
                            return

            out_tx = getattr(sc, "output_transcription", None)
            if out_tx and getattr(out_tx, "text", None):
                delta = str(out_tx.text)
                if delta.strip().lower() != "function":
                    if not transcripts.get("turn_id"):
                        import uuid

                        transcripts["turn_id"] = uuid.uuid4().hex[:12]
                    transcripts["reply_parts"].append(delta)
                    self.on_event({
                        "type": "turn_delta",
                        "turn_id": transcripts["turn_id"],
                        "delta": redact_secrets(delta),
                    })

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
                raw_reply = redact_secrets("".join(transcripts["reply_parts"]).strip())
                reply = "" if raw_reply.lower() == "function" else raw_reply
                turn_id = transcripts.get("turn_id")
                started = transcripts.get("turn_started_at")
                first_audio = transcripts.get("first_audio_at")
                latency_ms = (
                    int((first_audio - started) * 1000)
                    if (started and first_audio and first_audio >= started)
                    else None
                )
                transcripts["heard_parts"].clear()
                transcripts["reply_parts"].clear()
                transcripts["turn_id"] = None
                transcripts["turn_started_at"] = None
                transcripts["first_audio_at"] = None
                if self._speculative is not None:
                    self._speculative.reset_turn()
                with self._tool_events_lock:
                    tool_events = list(transcripts["tool_events"])
                    transcripts["tool_events"].clear()
                if heard or reply or tool_events:
                    if heard and getattr(self.brain, "task_state", None) is not None:
                        self.brain.task_state.set_goal(heard)
                    try:
                        sid = getattr(self.brain, "session_id", None)
                        if sid and heard:
                            await asyncio.to_thread(SessionRepository.append_message, sid, "user", heard)
                        if sid and reply:
                            await asyncio.to_thread(SessionRepository.append_message, sid, "model", reply)
                    except Exception:
                        pass
                    ev: dict[str, Any] = {
                        "type": "voice_turn",
                        "turn_id": turn_id,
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
            calls = list(tool_call.function_calls)

            async def _execute_tools_async() -> None:
                engine = getattr(self.brain, "engine", None)
                if engine is not None and hasattr(engine, "clear_interrupt"):
                    engine.clear_interrupt()
                responses: list[types.FunctionResponse] = []
                should_stop = False
                for call in calls:
                    if self._stop_event.is_set() or (engine is not None and getattr(engine, "is_interrupted", lambda: False)()):
                        responses.append(
                            types.FunctionResponse(
                                id=getattr(call, "id", None),
                                name=call.name,
                                response={"success": False, "interrupted": True, "message": "Stopped by user."},
                            )
                        )
                        continue
                    raw_args = dict(getattr(call, "args", None) or {})
                    result = await asyncio.to_thread(
                        self.brain.executor.execute, call.name, raw_args, False
                    )
                    with self._tool_events_lock:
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
                    if isinstance(result, dict) and call.name in _STATE_MUTATING_TOOLS and result.get("success"):
                        snap = await asyncio.to_thread(_snapshot_desktop_state, 6)
                        task_state = getattr(self.brain, "task_state", None)
                        anchor = task_state.to_prompt_anchor() if task_state is not None else ""
                        if snap.get("active_window") or snap.get("open_windows") or anchor:
                            result = {
                                **result,
                                "_desktop_context": {
                                    "active_window": snap["active_window"],
                                    "open_windows": snap["open_windows"],
                                    "task_state": anchor,
                                    "hint": "Stay in open windows/tabs; use close_browser_tab or ctrl+w for tabs, never re-open already-open apps.",
                                },
                            }
                    responses.append(
                        types.FunctionResponse(
                            id=getattr(call, "id", None),
                            name=call.name,
                            response=result,
                        )
                    )
                if not self._stop_event.is_set():
                    await session.send_tool_response(function_responses=responses)
                if should_stop:
                    self._trigger_voice_stop(speaker)

            # Execute in a background task so session.receive() stays LIVE for spoken "stop" barge-in!
            try:
                running_loop = asyncio.get_running_loop()
            except RuntimeError:
                running_loop = None
            if running_loop is not None and not hasattr(session, "_sync_test_mode"):
                task = running_loop.create_task(_execute_tools_async())
                self._active_tool_tasks.add(task)
                task.add_done_callback(self._active_tool_tasks.discard)
                # Let quick unit tests that await handle_server_message directly see immediate completion
                # only when no live stream is active
                if not self._running:
                    await task
            else:
                await _execute_tools_async()

    async def _run_async(self) -> None:
        import sounddevice as sd

        client = self._build_client()
        speaker = _SoundDeviceSpeakerStream(sample_rate=24000)
        self._speaker = speaker
        transcripts: dict[str, Any] = {
            "heard_parts": [],
            "reply_parts": [],
            "tool_events": [],
            "turn_started_at": None,
            "first_audio_at": None,
        }

        loop = asyncio.get_running_loop()
        pcm_queue: asyncio.Queue[bytes] = asyncio.Queue(maxsize=48)

        def _push_pcm(raw: bytes) -> None:
            if pcm_queue.full():
                try:
                    pcm_queue.get_nowait()
                except asyncio.QueueEmpty:
                    pass
            try:
                pcm_queue.put_nowait(raw)
            except asyncio.QueueFull:
                pass

        def _mic_callback(indata, _frames, _time_info, _status) -> None:
            if not self._stop_event.is_set():
                raw = bytes(indata)
                # Strong echo gate prevents laptop speaker playback from cutting off Brady mid-sentence
                if speaker.is_speaking and _pcm_rms(raw) < 0.062:
                    return
                try:
                    loop.call_soon_threadsafe(_push_pcm, raw)
                except RuntimeError:
                    pass

        reconnect_attempts = 0
        max_reconnects = 4
        try:
            with sd.RawInputStream(
                samplerate=16000,
                channels=1,
                dtype="int16",
                blocksize=640,
                callback=_mic_callback,
            ):
                while not self._stop_event.is_set():
                    self._go_away_seen = False
                    config = self._build_config()
                    self.on_event({
                        "type": "voice_status",
                        "message": f"Gemini Live streaming ({self.model})...",
                        "live_running": True,
                    })
                    try:
                        async with client.aio.live.connect(model=self.model, config=config) as session:
                            reconnect_attempts = 0

                            async def _sender() -> None:
                                while not self._stop_event.is_set() and not self._go_away_seen:
                                    try:
                                        chunk = await asyncio.wait_for(pcm_queue.get(), timeout=0.1)
                                    except asyncio.TimeoutError:
                                        continue
                                    if _pcm_rms(chunk) >= 0.012:
                                        if transcripts.get("turn_started_at") is None:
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

                            video_queue: asyncio.Queue[bytes] = asyncio.Queue(maxsize=2)

                            def _on_live_frame(jpeg_bytes: bytes, _title: str, _diff: float, hidden: int) -> None:
                                if hidden > 0:
                                    self.on_event({
                                        "type": "overlay_event",
                                        "event": {"kind": "caption", "text": f"{hidden} private window hidden", "tone": "paused", "duration_ms": 1400},
                                    })
                                def _enqueue_vid(data=jpeg_bytes):
                                    if video_queue.full():
                                        try:
                                            video_queue.get_nowait()
                                        except asyncio.QueueEmpty:
                                            pass
                                    try:
                                        video_queue.put_nowait(data)
                                    except asyncio.QueueFull:
                                        pass
                                try:
                                    loop.call_soon_threadsafe(_enqueue_vid)
                                except RuntimeError:
                                    pass

                            def _sync_frame_stream() -> None:
                                if self.enable_screen_stream and self._frame_stream is None:
                                    from intelligence.frame_stream import DesktopFrameStream

                                    self._frame_stream = DesktopFrameStream(
                                        on_frame=_on_live_frame,
                                        idle_fps=0.5,
                                        burst_fps=1.0,
                                        max_width=768,
                                        jpeg_quality=70,
                                    )
                                    self._frame_stream.start()
                                elif not self.enable_screen_stream and self._frame_stream is not None:
                                    self._frame_stream.stop()
                                    self._frame_stream = None

                            _sync_frame_stream()

                            async def _video_sender() -> None:
                                while not self._stop_event.is_set() and not self._go_away_seen:
                                    _sync_frame_stream()
                                    try:
                                        jpg = await asyncio.wait_for(video_queue.get(), timeout=0.5)
                                    except asyncio.TimeoutError:
                                        continue
                                    if self.enable_screen_stream:
                                        await session.send_realtime_input(
                                            video=types.Blob(data=jpg, mime_type="image/jpeg")
                                        )

                            send_task = asyncio.create_task(_sender())
                            recv_task = asyncio.create_task(_receiver())
                            vid_task = asyncio.create_task(_video_sender())
                            try:
                                await asyncio.wait(
                                    [send_task, recv_task, vid_task],
                                    return_when=asyncio.FIRST_COMPLETED,
                                )
                            finally:
                                send_task.cancel()
                                recv_task.cancel()
                                vid_task.cancel()
                                if self._frame_stream is not None:
                                    self._frame_stream.stop()
                                    self._frame_stream = None
                        if self._stop_event.is_set():
                            break
                        if self._go_away_seen:
                            continue
                        reconnect_attempts += 1
                    except Exception as err:
                        if self._stop_event.is_set():
                            break
                        err_l = str(err).lower()
                        # Don't spin retrying permanent auth/config errors or stale resume handles
                        if any(tok in err_l for tok in ("401", "403", "api key", "unauthenticated", "permission denied")):
                            self._resume_handle = None
                            self.on_event({
                                "type": "voice_status",
                                "message": f"Gemini Live authentication error: {redact_secrets(str(err))}",
                                "live_running": False,
                            })
                            break
                        self._resume_handle = None
                        reconnect_attempts += 1
                        if reconnect_attempts > max_reconnects:
                            self.on_event({
                                "type": "voice_status",
                                "message": f"Gemini Live error: {redact_secrets(str(err))}",
                                "live_running": False,
                            })
                            break
                        backoff = min(8.0, 0.6 * (2 ** (reconnect_attempts - 1)))
                        self.on_event({
                            "type": "voice_status",
                            "message": f"Reconnecting live voice ({reconnect_attempts}/{max_reconnects})…",
                            "live_running": True,
                        })
                        await asyncio.sleep(backoff)
                    if reconnect_attempts > max_reconnects:
                        break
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
