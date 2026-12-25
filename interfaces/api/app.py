import asyncio
from collections import deque
from contextlib import asynccontextmanager
from dataclasses import asdict
from datetime import datetime, timedelta, timezone
from email.parser import BytesParser
from email.policy import default as email_default_policy
import logging
import json
from mimetypes import guess_type
import os
import re
import socket
import sys
import threading
import time
from typing import Any, Callable
import uuid
import warnings
import anyio
from fastapi import Depends, FastAPI, HTTPException, Query, Request, WebSocket, WebSocketDisconnect, status
from fastapi.responses import Response
from pydantic import BaseModel, Field, StrictBool

from agent.brain import BradyBrain
from config.runtime_prefs import load_runtime_prefs, save_runtime_prefs
from config.settings import DATA_ROOT, ENV_FILE, IS_PACKAGED, save_env_values, settings
from core.agent import AgentTurnResult
from core.input_guard import PhysicalInputGuard
from core.safety import redact_secrets
from core.ux_narrator import narrate_approval, narrate_tool_done
from intelligence.speaker_auth import (
    SpeakerAuthenticator,
    ensure_neural_speaker_model,
    extract_neural_wav_voiceprint,
    is_neural_speaker_model_ready,
    warmup_neural_speaker_model,
)
from intelligence.tts import POPULAR_EDGE_VOICES, TTSEngine, warmup_piper_voice
from intelligence.voice import (
    AUDIO_MIME_TYPES,
    LocalWhisperSTT,
    VoiceAssistant,
    classify_active_task_voice_command,
    classify_local_voice_intent,
    parse_spoken_approval,
    record_microphone_wav,
    record_vad_utterance_wav,
    should_speak_turn,
)
from interfaces.api.auth import TokenVerifier
from interfaces.api.jobs import BackgroundJobManager, WebSocketHub
from memory.database import get_connection, prune_audit_logs
from memory.fts_memory import search_memories_hybrid
from memory.memory_manager import delete_memory, retrieve_memory, save_memory, update_memory
from memory.repositories import (
    BackgroundJobRepository,
    ProjectRepository,
    ReminderRepository,
    TaskRepository,
)
from personalization.pending_preference_manager import resolve_pending_preference


class ChatRequest(BaseModel):
    message: str = Field(..., min_length=1)


class ApprovalRequestBody(BaseModel):
    approved: StrictBool
    approval_id: str | None = Field(default=None, max_length=64)


class JobRequestBody(BaseModel):
    prompt: str = Field(..., min_length=1)


class PreferenceResolveBody(BaseModel):
    confirmation: str = Field(..., min_length=1)


class VoiceSettingsBody(BaseModel):
    speak_replies: StrictBool | None = None
    voice_reply_mode: str | None = None
    wake_word_enabled: StrictBool | None = None
    tts_voice: str | None = None
    stt_model: str | None = None
    fast_tts: StrictBool | None = None
    live_engine: str | None = None
    brain_mode: str | None = None
    prefer_local_vision: StrictBool | None = None
    local_vlm_model: str | None = None
    local_chat_model: str | None = None
    cloud_model: str | None = None
    gemini_live_model: str | None = None


class SetupConfigBody(BaseModel):
    gemini_api_key: str = Field(..., max_length=256)
    comfort_preset: str | None = Field(default=None, max_length=32)
    onboarding_completed: StrictBool | None = None


class ComfortPresetBody(BaseModel):
    comfort_preset: str = Field(..., max_length=32)
    onboarding_completed: StrictBool | None = None


class BrowserDigestBody(BaseModel):
    url: str | None = Field(default=None, max_length=2000)
    instruction: str | None = Field(default=None, max_length=600)
    open_after: StrictBool = False


class ExplainScreenBody(BaseModel):
    question: str = Field(
        default="Briefly explain what is currently visible on the user's screen, highlighting key information, errors, or next actions.",
        max_length=600,
    )


class OpenFileBody(BaseModel):
    path: str = Field(..., min_length=1, max_length=1000)


class InterruptBody(BaseModel):
    reason: str = Field(default="Stopped by user. Ready for your next instruction.", max_length=300)


class SteerBody(BaseModel):
    instruction: str = Field(..., min_length=1, max_length=500)


class VisionStreamBody(BaseModel):
    enabled: StrictBool


class ReminderCreateBody(BaseModel):
    title: str = Field(..., min_length=1, max_length=240)
    remind_at: str | None = Field(default=None, max_length=64)
    minutes_from_now: int | None = Field(default=None, ge=1, le=43200)


class ReminderSnoozeBody(BaseModel):
    minutes: int = Field(default=10, ge=1, le=1440)


class MemoryCreateBody(BaseModel):
    category: str = Field(default="preference", max_length=32)
    content: str = Field(..., min_length=1, max_length=1000)
    memory_key: str | None = Field(default=None, max_length=80)


class MemoryUpdateBody(BaseModel):
    content: str = Field(..., min_length=1, max_length=1000)


class SkillCreateBody(BaseModel):
    name: str = Field(..., min_length=1, max_length=80)
    steps: list[dict[str, Any]] = Field(..., min_length=1, max_length=25)
    trigger_phrase: str = Field(default="", max_length=160)
    description: str = Field(default="", max_length=400)


class SkillRunBody(BaseModel):
    params: dict[str, Any] = Field(default_factory=dict)


class TrackpadActionBody(BaseModel):
    action: str = Field(..., max_length=24)  # click | double_click | right_click | move | scroll | type
    x_norm: float | None = Field(default=None, ge=0.0, le=1.0)
    y_norm: float | None = Field(default=None, ge=0.0, le=1.0)
    dx: int = Field(default=0, ge=-2000, le=2000)
    dy: int = Field(default=0, ge=-2000, le=2000)
    text: str | None = Field(default=None, max_length=400)
    press_enter: StrictBool = False


def _send_push_webhook(title: str, body: str, webhook_url: str) -> bool:
    """Optional external phone push (e.g. ntfy.sh topic or webhook) when Brady app is closed."""
    clean_url = (webhook_url or "").strip()
    if not clean_url or not (clean_url.startswith("https://") or clean_url.startswith("http://")):
        return False
    try:
        import requests

        clean_title = redact_secrets((title or "Brady Reminder").strip())[:120]
        clean_body = redact_secrets((body or "").strip())[:500]
        lower = clean_url.lower()
        if "ntfy." in lower:
            resp = requests.post(
                clean_url,
                data=clean_body.encode("utf-8"),
                headers={"Title": clean_title, "Priority": "high", "Tags": "bell"},
                timeout=4.0,
            )
        elif "discord.com/api/webhooks" in lower:
            resp = requests.post(
                clean_url,
                json={"content": f"**{clean_title}**\n{clean_body}"},
                timeout=4.0,
            )
        else:
            resp = requests.post(
                clean_url,
                json={"title": clean_title, "body": clean_body, "text": f"{clean_title}: {clean_body}"},
                timeout=4.0,
            )
        return 200 <= resp.status_code < 300
    except Exception:
        return False


class WidgetSettingsBody(BaseModel):
    desktop_widget_enabled: StrictBool | None = None
    desktop_widget_size: int | None = Field(default=None, ge=40, le=120)
    desktop_widget_opacity: float | None = Field(default=None, ge=0.45, le=1.0)
    desktop_widget_layout: str | None = None
    desktop_widget_auto_theme: StrictBool | None = None
    in_app_orb_enabled: StrictBool | None = None
    in_app_orb_size: int | None = Field(default=None, ge=38, le=90)
    widget_orbs_enabled: list[str] | None = None


_LAN_URLS_CACHE: dict[int, tuple[float, list[str]]] = {}
_LAN_URLS_CACHE_TTL = 20.0


def _discover_lan_urls(port: int, *, use_cache: bool = True) -> list[str]:
    """Return permanent Tailscale URLs first, followed by LAN/hotspot IPv4 URLs for Android setup."""
    import ipaddress
    import shutil
    import subprocess

    now = time.monotonic()
    if use_cache:
        cached = _LAN_URLS_CACHE.get(port)
        if cached is not None and (now - cached[0]) < _LAN_URLS_CACHE_TTL:
            return list(cached[1])

    tailscale_urls: list[str] = []
    if shutil.which("tailscale"):
        try:
            proc = subprocess.run(
                ["tailscale", "status", "--self", "--json"],
                capture_output=True,
                text=True,
                timeout=1.5,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                shell=False,
            )
            if proc.returncode == 0 and proc.stdout.strip():
                ts_data = json.loads(proc.stdout)
                self_node = ts_data.get("Self") or {}
                dns_name = str(self_node.get("DNSName") or "").strip().rstrip(".")
                if dns_name:
                    tailscale_urls.append(f"http://{dns_name}:{port}")
                for ts_ip in self_node.get("TailscaleIPs") or []:
                    ts_ip_s = str(ts_ip).strip()
                    if "." in ts_ip_s:
                        url = f"http://{ts_ip_s}:{port}"
                        if url not in tailscale_urls:
                            tailscale_urls.append(url)
        except Exception:
            pass

    cgnat = ipaddress.ip_network("100.64.0.0/10")
    ips: list[str] = []
    try:
        hostname = socket.gethostname()
        for info in socket.getaddrinfo(hostname, None, socket.AF_INET):
            ip = str(info[4][0])
            if ip.startswith(("127.", "169.254.")):
                continue
            if ip not in ips:
                ips.append(ip)
    except OSError:
        pass
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("8.8.8.8", 80))
            primary = str(s.getsockname()[0])
            if primary and not primary.startswith(("127.", "169.254.")):
                if primary in ips:
                    ips.remove(primary)
                ips.insert(0, primary)
    except OSError:
        pass

    def _sort_key(ip: str) -> tuple[int, str]:
        try:
            if ipaddress.ip_address(ip) in cgnat:
                return (0, ip)  # Tailscale IPv4 always first
        except ValueError:
            pass
        if ip.startswith(("192.168.56.", "172.31.", "172.17.")):
            return (3, ip)
        if ip.startswith(("10.", "192.168.")):
            return (1, ip)
        return (2, ip)

    ordered = sorted(ips, key=_sort_key)
    out = list(tailscale_urls)
    for ip in ordered:
        url = f"http://{ip}:{port}"
        if url not in out:
            out.append(url)
    _LAN_URLS_CACHE[port] = (now, list(out))
    return out


class _TokenRedactingLogFilter(logging.Filter):
    _TOKEN_QS_RE = re.compile(r"((?:token|ticket)=)[^&\s\"']+", re.IGNORECASE)

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            if isinstance(record.msg, str) and ("token=" in record.msg or "ticket=" in record.msg):
                record.msg = self._TOKEN_QS_RE.sub(r"\1[REDACTED]", record.msg)
            if record.args:
                if isinstance(record.args, tuple):
                    record.args = tuple(
                        self._TOKEN_QS_RE.sub(r"\1[REDACTED]", a) if isinstance(a, str) else a
                        for a in record.args
                    )
        except Exception:
            pass
        return True


class MicEnrollBody(BaseModel):
    phrases: int = Field(default=5, ge=1, le=5)
    passphrase: str | None = None


class MicTurnBody(BaseModel):
    duration_seconds: float | None = Field(default=None, ge=0.2, le=30.0)
    speak: StrictBool | None = None


_SENTENCE_SPLIT_RE = re.compile(r"(?<=[.!?])\s+")


class SentenceAccumulator:
    """Buffers streamed LLM deltas and releases complete spoken sentences immediately."""

    def __init__(self, min_chars: int = 24):
        self._buf = ""
        self._min_chars = min_chars

    def push(self, delta: str) -> list[str]:
        if not delta:
            return []
        self._buf += delta
        ready: list[str] = []
        while len(self._buf) >= self._min_chars:
            parts = _SENTENCE_SPLIT_RE.split(self._buf, maxsplit=1)
            if len(parts) < 2:
                break
            sent = parts[0].strip()
            self._buf = parts[1]
            if sent:
                ready.append(sent)
        return ready

    def flush(self) -> str:
        rem = self._buf.strip()
        self._buf = ""
        return rem


def _enrich_tool_events(tool_events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    enriched: list[dict[str, Any]] = []
    for ev in tool_events or []:
        if not isinstance(ev, dict):
            continue
        tname = str(ev.get("tool") or "")
        targs = ev.get("args") if isinstance(ev.get("args"), dict) else {}
        tres = ev.get("result")
        enriched.append({**ev, "display": narrate_tool_done(tname, targs, tres)})
    return enriched


def _enrich_approval_payload(
    approval: dict[str, Any] | None,
    brain_inst: Any | None = None,
) -> dict[str, Any] | None:
    if not approval:
        return None
    tool = str(approval.get("tool") or "")
    args = approval.get("args") if isinstance(approval.get("args"), dict) else {}
    reason = str(approval.get("reason") or "")
    enriched = {
        **approval,
        "display": narrate_approval(tool, args, reason),
    }
    if (
        brain_inst is not None
        and tool in {"gui_click", "visual_click"}
        and isinstance(args.get("x"), int)
        and isinstance(args.get("y"), int)
    ):
        thumb_fn = getattr(getattr(brain_inst, "computer_toolkit", None), "capture_preview_thumbnail", None)
        if callable(thumb_fn):
            thumb = thumb_fn(args["x"], args["y"])
            if thumb:
                enriched["preview_image"] = thumb
    return enriched


def _serialize_turn(
    turn: AgentTurnResult,
    latency_ms: int | None = None,
    route: str | None = None,
    brain_inst: Any | None = None,
) -> dict[str, Any]:
    approval_raw = asdict(turn.approval_request) if turn.approval_request else None
    out = {
        "reply": turn.reply,
        "tool_rounds": turn.tool_rounds,
        "tool_events": _enrich_tool_events(turn.tool_events),
        "hit_limit": turn.hit_limit,
        "approval_request": _enrich_approval_payload(approval_raw, brain_inst=brain_inst),
    }
    if latency_ms is not None:
        out["latency_ms"] = int(latency_ms)
    if route is not None:
        out["route"] = route
    if getattr(turn, "interrupted", False):
        out["interrupted"] = True
    return out


def _fetch_pending_preferences() -> list[dict[str, Any]]:
    conn = get_connection()
    try:
        now = datetime.now(timezone.utc).isoformat()
        rows = conn.execute(
            """
            SELECT id, preference, event_type, context_key, occurrences, status, expires_at
            FROM pending_preferences
            WHERE status = 'pending' AND expires_at > ?
            ORDER BY id ASC
            """,
            (now,),
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def _fetch_audit_logs(limit: int = 30) -> list[dict[str, Any]]:
    if isinstance(limit, bool) or not isinstance(limit, int) or limit <= 0:
        raise ValueError("limit must be a positive integer.")
    conn = get_connection()
    try:
        rows = conn.execute(
            """
            SELECT id, tool_name, risk_tier, decision, args_summary, outcome_summary, duration_ms, created_at
            FROM audit_logs
            ORDER BY id DESC
            LIMIT ?
            """,
            (limit,),
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


MAX_MULTIPART_BYTES = 25 * 1024 * 1024  # 25 MB upload safety cap


async def _parse_multipart_form(
    request: Request,
    max_bytes: int = MAX_MULTIPART_BYTES,
) -> tuple[dict[str, dict[str, Any]], dict[str, str]]:
    """Parse multipart/form-data without external dependencies while preserving exact binary bytes."""
    content_type = request.headers.get("content-type", "")
    match = re.search(r'boundary=(?:"([^"]+)"|([^;\s]+))', content_type, re.IGNORECASE)
    if "multipart/form-data" not in content_type.lower() or not match:
        raise HTTPException(status_code=400, detail="Expected multipart/form-data upload.")

    boundary_str = match.group(1) or match.group(2)
    raw_body = await request.body()
    if not raw_body:
        raise HTTPException(status_code=400, detail="Empty upload body.")
    if len(raw_body) > max_bytes:
        raise HTTPException(status_code=413, detail="Upload exceeds size limit.")

    delimiter = b"--" + boundary_str.encode("latin-1")
    chunks = raw_body.split(delimiter)
    if len(chunks) < 3:
        raise HTTPException(status_code=400, detail="Malformed multipart payload.")

    files: dict[str, dict[str, Any]] = {}
    fields: dict[str, str] = {}

    for chunk in chunks[1:]:
        if chunk.startswith(b"--"):
            break
        if chunk.startswith(b"\r\n"):
            chunk = chunk[2:]
        elif chunk.startswith(b"\n"):
            chunk = chunk[1:]

        sep_idx = chunk.find(b"\r\n\r\n")
        sep_len = 4
        if sep_idx == -1:
            sep_idx = chunk.find(b"\n\n")
            sep_len = 2
        if sep_idx == -1:
            continue

        header_bytes = chunk[:sep_idx]
        payload = chunk[sep_idx + sep_len :]
        if payload.endswith(b"\r\n"):
            payload = payload[:-2]
        elif payload.endswith(b"\n"):
            payload = payload[:-1]

        headers_msg = BytesParser(policy=email_default_policy).parsebytes(header_bytes + b"\r\n\r\n")
        name = headers_msg.get_param("name", header="content-disposition")
        if not name:
            continue
        filename = headers_msg.get_filename()
        part_type = (headers_msg.get_content_type() or "application/octet-stream").lower()

        if filename is not None:
            files[name] = {
                "filename": filename,
                "content_type": part_type,
                "bytes": payload,
            }
        else:
            fields[name] = payload.decode("utf-8", errors="replace")

    return files, fields


def create_app(
    brain: BradyBrain | None = None,
    job_brain_factory: Callable[[], BradyBrain] | None = None,
    api_token: str | None = None,
    enable_reminder_loop: bool = True,
    reminder_poll_seconds: float = 15.0,
    speaker_auth: SpeakerAuthenticator | None = None,
    tts_engine: TTSEngine | None = None,
    local_stt: LocalWhisperSTT | None = None,
    vad_recorder: Callable[..., bytes | None] | None = None,
    mic_recorder: Callable[..., bytes] | None = None,
    concurrent_live_listener: bool | None = None,
) -> FastAPI:
    """Create the Always-On FastAPI Brady server with auth, async jobs, voice auth, and WebSockets."""
    saved_prefs = load_runtime_prefs()
    verifier = TokenVerifier(api_token)
    ws_hub = WebSocketHub()
    auth_engine = speaker_auth or SpeakerAuthenticator.create_advanced(threshold=settings.speaker_threshold)
    tts = tts_engine or TTSEngine()
    if tts_engine is None:
        if saved_prefs.get("tts_voice"):
            tts.set_voice(str(saved_prefs["tts_voice"]))
        if saved_prefs.get("fast_tts") is True:
            tts.set_provider("fast")
        elif saved_prefs.get("fast_tts") is False:
            tts.set_provider("edge")
    stt_instance = local_stt
    preferred_stt_model = str(saved_prefs.get("stt_model") or settings.stt_model).strip()
    voice_lock = threading.Lock()
    _raw_reply_mode = str(saved_prefs.get("voice_reply_mode", "smart")).strip().lower()
    voice_state: dict[str, Any] = {
        "speak_replies": bool(saved_prefs.get("speak_replies", True)),
        "voice_reply_mode": _raw_reply_mode if _raw_reply_mode in {"smart", "always", "off"} else "smart",
        "wake_word_enabled": bool(saved_prefs.get("wake_word_enabled", True)),
        "live_engine": (
            "whisper"
            if vad_recorder is not None
            else (str(saved_prefs.get("live_engine", "gemini_live")).strip().lower() or "gemini_live")
        ),
        "live_running": False,
        "last_heard": "",
        "last_status": "Idle",
    }
    live_stop_event: threading.Event | None = None
    live_external_stop_event: threading.Event | None = None
    live_confirm_interrupt = threading.Event()
    live_thread: threading.Thread | None = None
    gemini_live_session = None
    live_follow_up_until = 0.0
    widget_show_state = {"nonce": 0}
    active_task_lock = threading.Lock()
    active_task_state = {"count": 0}
    overlay_queue: deque[str] = deque(maxlen=12)
    enable_concurrent_live = (vad_recorder is None) if concurrent_live_listener is None else bool(concurrent_live_listener)

    def _begin_active_task() -> None:
        with active_task_lock:
            active_task_state["count"] += 1

    def _end_active_task() -> None:
        with active_task_lock:
            active_task_state["count"] = max(0, active_task_state["count"] - 1)

    def _is_task_active() -> bool:
        with active_task_lock:
            return active_task_state["count"] > 0

    def _interrupt_live_confirmation() -> None:
        live_confirm_interrupt.set()
        try:
            tts.stop()
        except Exception:
            pass

    def _pending_approval_dict(brain_inst: BradyBrain | None = None) -> dict[str, Any] | None:
        target = brain_inst or _get_brain()
        info = target.engine.pending_approval_info()
        if info is None:
            return None
        payload = asdict(info)
        aid = target.engine.pending_approval_id()
        if aid:
            payload["approval_id"] = aid
        return _enrich_approval_payload(payload, brain_inst=target)

    def _get_local_stt() -> LocalWhisperSTT | None:
        nonlocal stt_instance
        if stt_instance is None and settings.stt_provider in {"auto", "faster_whisper"}:
            stt_instance = LocalWhisperSTT(model_name=preferred_stt_model)
            stt_instance.ensure_ready_nonblocking()
        return stt_instance

    def _build_assistant() -> VoiceAssistant:
        llm = getattr(_get_brain(), "llm", None)
        is_local_only = str(getattr(llm, "mode", "hybrid")).strip().lower() == "local"
        return VoiceAssistant(
            _get_brain(),
            speaker=tts,
            recorder=mic_recorder or record_microphone_wav,
            speaker_auth=auth_engine,
            require_speaker_auth=settings.speaker_auth_mode,
            local_stt=_get_local_stt(),
            wake_word_enabled=bool(voice_state["wake_word_enabled"]),
            use_transcript_routing=True,
            enable_fast_router=True,
            local_only=is_local_only,
            reply_mode=str(voice_state.get("voice_reply_mode", "smart")),
        )

    def _default_brain() -> BradyBrain:
        return brain if brain is not None else BradyBrain()

    active_brain: BradyBrain | None = brain
    prefs_applied = False
    _shared_brain_lock = asyncio.Lock()
    frame_stream_holder: dict[str, Any] = {"stream": None}

    def _get_or_create_frame_stream():
        fs = frame_stream_holder.get("stream")
        if fs is None:
            from intelligence.frame_stream import DesktopFrameStream

            def _on_frame(_jpg: bytes, _title: str, _diff_pct: float, hidden: int) -> None:
                if hidden > 0:
                    _emit_ws_from_thread({
                        "type": "overlay_event",
                        "event": {"kind": "caption", "text": f"{hidden} private window hidden", "tone": "paused", "duration_ms": 1400},
                    })

            fs = DesktopFrameStream(on_frame=_on_frame)
            frame_stream_holder["stream"] = fs
        return fs

    def _get_session_lock(_session_key: str = "default") -> asyncio.Lock:
        # All requests share one active BradyBrain (conversation, _pending_batch, _interrupt_event),
        # so serialize brain mutations strictly while keeping /chat/interrupt and /approvals/pending lock-free.
        return _shared_brain_lock

    chat_lock = _shared_brain_lock
    runtime_api_key = {"value": (settings.gemini_api_key or "").strip()}
    input_guard_holder: dict[str, PhysicalInputGuard | None] = {"guard": None}
    event_loop_holder: dict[str, asyncio.AbstractEventLoop | None] = {"loop": None}

    def _emit_ws_from_thread(payload: dict[str, Any]) -> None:
        ev_loop = event_loop_holder.get("loop")
        if ev_loop is None or ev_loop.is_closed():
            return
        try:
            asyncio.run_coroutine_threadsafe(ws_hub.broadcast(payload), ev_loop)
        except Exception:
            pass

    def _handle_user_takeover(reason: str) -> None:
        try:
            tts.stop()
        except Exception:
            pass
        _interrupt_live_confirmation()
        if active_brain is not None and hasattr(active_brain, "interrupt"):
            try:
                active_brain.interrupt(reason=reason)
            except Exception:
                pass
        _emit_ws_from_thread({
            "type": "turn_interrupted",
            "message": reason,
            "paused_by_user": True,
            "clear_approval": True,
        })
        _emit_ws_from_thread({
            "type": "overlay_event",
            "event": {"kind": "caption", "text": reason, "tone": "paused", "duration_ms": 3200},
        })
        _emit_ws_from_thread({
            "type": "overlay_event",
            "event": {"kind": "edge", "state": "paused"},
        })

    def _apply_api_key_to_brain(target_brain: BradyBrain, new_key: str) -> None:
        llm_obj = getattr(target_brain, "llm", None)
        cloud_obj = getattr(llm_obj, "cloud", None) if llm_obj is not None else None
        for cand in (cloud_obj, llm_obj):
            if cand is None:
                continue
            if callable(getattr(cand, "set_api_key", None)):
                cand.set_api_key(new_key)
                return
            if hasattr(cand, "api_key"):
                cand.api_key = new_key
                if hasattr(cand, "_client"):
                    cand._client = None
                return

    def _get_brain() -> BradyBrain:
        nonlocal active_brain, prefs_applied
        if active_brain is None:
            active_brain = _default_brain()
        if not prefs_applied:
            prefs_applied = True
            llm = getattr(active_brain, "llm", None)
            if saved_prefs.get("brain_mode") and callable(getattr(llm, "set_mode", None)):
                llm.set_mode(str(saved_prefs["brain_mode"]))
            if "prefer_local_vision" in saved_prefs and hasattr(llm, "prefer_local_vision"):
                llm.prefer_local_vision = bool(saved_prefs["prefer_local_vision"])
            if saved_prefs.get("local_vlm_model") and getattr(llm, "local", None) is not None:
                llm.local.model = str(saved_prefs["local_vlm_model"])
            if saved_prefs.get("local_chat_model") and getattr(llm, "local", None) is not None:
                llm.local.chat_model = str(saved_prefs["local_chat_model"])
            if saved_prefs.get("cloud_model"):
                cloud_obj = getattr(llm, "cloud", None)
                if callable(getattr(cloud_obj, "set_model", None)):
                    cloud_obj.set_model(str(saved_prefs["cloud_model"]))
                elif hasattr(cloud_obj, "model"):
                    cloud_obj.model = str(saved_prefs["cloud_model"])
            if saved_prefs.get("comfort_preset") and hasattr(active_brain, "set_comfort_preset"):
                try:
                    active_brain.set_comfort_preset(str(saved_prefs["comfort_preset"]))
                except Exception:
                    pass
            if hasattr(active_brain, "set_overlay_notifier"):
                active_brain.set_overlay_notifier(
                    lambda ev: _emit_ws_from_thread({"type": "overlay_event", "event": ev})
                )
            if hasattr(active_brain, "engine") and active_brain.engine is not None:
                active_brain.engine.on_event = lambda ev: (
                    _emit_ws_from_thread(ev),
                    ev.get("type") == "step_start"
                    and _emit_ws_from_thread({
                        "type": "overlay_event",
                        "event": {"kind": "caption", "text": ev.get("label", "Working…"), "tone": "acting", "duration_ms": 2200},
                    }),
                )
        return active_brain

    def _worker_factory() -> BradyBrain:
        if job_brain_factory is not None:
            return job_brain_factory()
        worker_brain = BradyBrain()
        if runtime_api_key["value"]:
            _apply_api_key_to_brain(worker_brain, runtime_api_key["value"])
        return worker_brain

    job_manager = BackgroundJobManager(_worker_factory, ws_hub=ws_hub)

    async def _broadcast_reminder_sync() -> dict[str, Any]:
        pending = await anyio.to_thread.run_sync(ReminderRepository.list_pending_reminders)
        triggered = await anyio.to_thread.run_sync(ReminderRepository.list_triggered_reminders, 30)
        payload = {
            "reminders": pending,
            "triggered": triggered,
            "unread_count": len(triggered),
        }
        await ws_hub.broadcast({"type": "reminder_sync", **payload})
        return payload

    async def _reminder_poller():
        while True:
            try:
                now_iso = datetime.now(timezone.utc).isoformat()
                due = await anyio.to_thread.run_sync(ReminderRepository.get_due_reminders, now_iso)
                for rem in due:
                    triggered = await anyio.to_thread.run_sync(
                        ReminderRepository.mark_triggered, rem["id"]
                    )
                    if triggered:
                        unread_items = await anyio.to_thread.run_sync(
                            ReminderRepository.list_triggered_reminders, 30
                        )
                        unread_count = len(unread_items)
                        rem_title = str(rem.get("title") or "Reminder due")
                        await ws_hub.broadcast({
                            "type": "reminder_due",
                            "reminder": rem,
                            "title": "Brady Reminder",
                            "body": rem_title,
                            "unread_count": unread_count,
                            "triggered_reminders": unread_items,
                        })
                        if settings.push_webhook_url:
                            threading.Thread(
                                target=_send_push_webhook,
                                args=("Brady Reminder", rem_title, settings.push_webhook_url),
                                daemon=True,
                                name="brady-reminder-push",
                            ).start()
            except asyncio.CancelledError:
                raise
            except Exception as error:
                warnings.warn(f"Reminder poller error: {error}", RuntimeWarning)
            await asyncio.sleep(reminder_poll_seconds)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        event_loop_holder["loop"] = asyncio.get_running_loop()
        for log_name in ("uvicorn.access", "uvicorn.error"):
            target_log = logging.getLogger(log_name)
            if not any(isinstance(f, _TokenRedactingLogFilter) for f in target_log.filters):
                target_log.addFilter(_TokenRedactingLogFilter())
        recovered = await anyio.to_thread.run_sync(job_manager.recover_stale_jobs)
        if recovered:
            warnings.warn(f"Marked {recovered} interrupted background job(s) from prior session.", RuntimeWarning)
        brain_inst = _get_brain()
        if enable_reminder_loop and sys.platform == "win32":
            guard = PhysicalInputGuard(
                on_takeover=_handle_user_takeover,
                on_panic=_handle_user_takeover,
            )
            if hasattr(brain_inst, "attach_input_guard"):
                brain_inst.attach_input_guard(guard)
            guard.start()
            input_guard_holder["guard"] = guard
        if enable_reminder_loop and getattr(tts, "provider", "edge") in {"piper", "fast"} and tts_engine is None:
            active_piper = str(getattr(tts, "piper_voice", None) or "en_US-ryan-medium")
            threading.Thread(
                target=warmup_piper_voice,
                args=(active_piper,),
                daemon=True,
                name="brady-piper-warmup",
            ).start()
        if enable_reminder_loop:
            def _bg_retention_prune() -> None:
                try:
                    prune_audit_logs(max_days=60, max_rows=25000)
                except Exception:
                    pass
                try:
                    if hasattr(brain_inst, "recall_lite") and brain_inst.recall_lite is not None:
                        brain_inst.recall_lite.prune_old_events(days=30, max_rows=20000)
                except Exception:
                    pass

            threading.Thread(target=_bg_retention_prune, daemon=True, name="brady-retention-prune").start()
            _get_local_stt()
            threading.Thread(
                target=warmup_neural_speaker_model,
                daemon=True,
                name="brady-speaker-warmup",
            ).start()
            llm_obj = getattr(_get_brain(), "llm", None)
            local_obj = getattr(llm_obj, "local", None)
            if (
                str(getattr(llm_obj, "mode", "hybrid")).strip().lower() in {"local", "hybrid"}
                and callable(getattr(local_obj, "warmup", None))
            ):
                threading.Thread(
                    target=local_obj.warmup,
                    daemon=True,
                    name="brady-ollama-warmup",
                ).start()
        poller_task = (
            asyncio.create_task(_reminder_poller()) if enable_reminder_loop else None
        )
        try:
            yield
        finally:
            if gemini_live_session is not None:
                try:
                    gemini_live_session.stop()
                except Exception:
                    pass
            if live_external_stop_event is not None:
                live_external_stop_event.set()
            if live_stop_event is not None:
                live_stop_event.set()
            live_confirm_interrupt.set()
            tts.stop()
            if live_thread is not None and live_thread.is_alive():
                live_thread.join(timeout=2.0)
            if poller_task is not None:
                poller_task.cancel()
                try:
                    await poller_task
                except asyncio.CancelledError:
                    pass
            await job_manager.wait_all()
            fs_obj = frame_stream_holder.get("stream")
            if fs_obj is not None:
                fs_obj.stop()
                frame_stream_holder["stream"] = None
            guard_obj = input_guard_holder.get("guard")
            if guard_obj is not None:
                guard_obj.stop()
                input_guard_holder["guard"] = None
            try:
                await anyio.to_thread.run_sync(_get_brain().cancel_pending_tool)
                await anyio.to_thread.run_sync(_get_brain().end_session, False)
            except Exception:
                pass

    app = FastAPI(title="Brady Personal AI Core", version="1.0.0", lifespan=lifespan)

    @app.get("/")
    async def root():
        return {
            "service": "Brady Personal AI Core",
            "status": "ok",
            "version": "1.0.0",
            "docs": "/docs",
            "health": "/health",
        }

    @app.get("/health")
    async def health():
        return {"status": "ok", "version": "1.0.0"}

    @app.post("/auth/ws_ticket", dependencies=[Depends(verifier.verify_http)])
    async def issue_ws_ticket_endpoint():
        ticket = verifier.issue_ws_ticket(ttl_seconds=60.0)
        return {"ticket": ticket, "expires_in": 60}

    @app.get("/setup/status", dependencies=[Depends(verifier.verify_http)])
    async def get_setup_status():
        prefs = load_runtime_prefs()
        return {
            "gemini_api_key_configured": bool(runtime_api_key["value"]),
            "is_packaged": bool(IS_PACKAGED),
            "data_dir": str(DATA_ROOT),
            "env_path": str(ENV_FILE),
            "api_port": settings.api_port,
            "comfort_preset": str(prefs.get("comfort_preset") or "balanced"),
            "onboarding_completed": bool(prefs.get("onboarding_completed", False)),
            "brain_mode": str(prefs.get("brain_mode") or settings.brain_mode),
        }

    @app.post("/setup/config", dependencies=[Depends(verifier.verify_http)])
    async def save_setup_config(body: SetupConfigBody):
        clean_key = (body.gemini_api_key or "").replace("\r", "").replace("\n", "").strip()
        if clean_key and len(clean_key) < 10:
            raise HTTPException(status_code=400, detail="API key looks too short. Paste your full Gemini API key.")
        if clean_key:
            try:
                save_env_values({"GEMINI_API_KEY": clean_key}, env_path=ENV_FILE)
            except Exception as error:
                raise HTTPException(status_code=500, detail=redact_secrets(str(error))) from error
            os.environ["GEMINI_API_KEY"] = clean_key
            runtime_api_key["value"] = clean_key
            if active_brain is not None:
                _apply_api_key_to_brain(active_brain, clean_key)
        pref_updates: dict[str, Any] = {}
        if body.comfort_preset is not None:
            cp = body.comfort_preset.strip().lower()
            if cp not in {"careful", "balanced", "fast"}:
                raise HTTPException(status_code=400, detail="comfort_preset must be careful, balanced, or fast.")
            pref_updates["comfort_preset"] = cp
            if active_brain is not None and hasattr(active_brain, "set_comfort_preset"):
                active_brain.set_comfort_preset(cp)
        if body.onboarding_completed is not None:
            pref_updates["onboarding_completed"] = bool(body.onboarding_completed)
        if pref_updates:
            save_runtime_prefs(pref_updates)
        return {
            "saved": True,
            "gemini_api_key_configured": bool(runtime_api_key["value"]),
            "env_path": str(ENV_FILE),
            "comfort_preset": str(load_runtime_prefs().get("comfort_preset") or "balanced"),
            "onboarding_completed": bool(load_runtime_prefs().get("onboarding_completed", False)),
        }

    @app.post("/setup/preferences", dependencies=[Depends(verifier.verify_http)])
    async def save_comfort_preferences(body: ComfortPresetBody):
        cp = body.comfort_preset.strip().lower()
        if cp not in {"careful", "balanced", "fast"}:
            raise HTTPException(status_code=400, detail="comfort_preset must be careful, balanced, or fast.")
        updates: dict[str, Any] = {"comfort_preset": cp}
        if body.onboarding_completed is not None:
            updates["onboarding_completed"] = bool(body.onboarding_completed)
        save_runtime_prefs(updates)
        if active_brain is not None and hasattr(active_brain, "set_comfort_preset"):
            active_brain.set_comfort_preset(cp)
        return {"saved": True, **updates}

    @app.get("/undo/history", dependencies=[Depends(verifier.verify_http)])
    async def get_undo_history(limit: int = Query(default=15, ge=1, le=50)):
        brain_inst = _get_brain()
        items = await anyio.to_thread.run_sync(brain_inst.file_toolkit.list_undo_history, limit)
        return {"history": items}

    @app.post("/undo/{undo_id}", dependencies=[Depends(verifier.verify_http)])
    async def revert_undo_item(undo_id: int):
        try:
            brain_inst = _get_brain()
            res = await anyio.to_thread.run_sync(brain_inst.file_toolkit.undo_file_action, undo_id)
            return res
        except ValueError as error:
            raise HTTPException(status_code=400, detail=redact_secrets(str(error))) from error
        except LookupError as error:
            raise HTTPException(status_code=404, detail=redact_secrets(str(error))) from error
        except Exception as error:
            raise HTTPException(status_code=500, detail=redact_secrets(str(error))) from error

    @app.get("/briefing", dependencies=[Depends(verifier.verify_http)])
    async def get_briefing():
        text = await anyio.to_thread.run_sync(_get_brain().get_startup_briefing)
        return {"briefing": text}

    def _current_widget_settings() -> dict[str, Any]:
        prefs = load_runtime_prefs()
        default_orbs = ["mic", "chat", "cmd", "reminders", "voice", "docx", "screen", "open"]
        raw_orbs = prefs.get("widget_orbs_enabled")
        enabled_orbs = (
            [str(x) for x in raw_orbs if str(x) in set(default_orbs)]
            if isinstance(raw_orbs, list) and len(raw_orbs) > 0
            else list(default_orbs)
        )
        # Migrate saved orb lists seamlessly so the new Reminders orb is available by default
        if "reminders" not in enabled_orbs and not prefs.get("widget_reminders_orb_hidden"):
            enabled_orbs.insert(min(3, len(enabled_orbs)), "reminders")
        layout = str(prefs.get("desktop_widget_layout") or "arc").lower()
        if layout not in {"arc", "ring"}:
            layout = "arc"
        unread_count = 0
        latest_rem_id = 0
        latest_rem_title = ""
        try:
            trig = ReminderRepository.list_triggered_reminders(5)
            unread_count = ReminderRepository.count_triggered_reminders()
            if trig:
                latest_rem_id = int(trig[0].get("id") or 0)
                latest_rem_title = str(trig[0].get("title") or "")
        except Exception:
            pass
        return {
            "desktop_widget_enabled": bool(prefs.get("desktop_widget_enabled", True)),
            "desktop_widget_size": max(40, min(120, int(prefs.get("desktop_widget_size", 60)))),
            "desktop_widget_opacity": max(0.45, min(1.0, float(prefs.get("desktop_widget_opacity", 0.94)))),
            "desktop_widget_layout": layout,
            "desktop_widget_auto_theme": bool(prefs.get("desktop_widget_auto_theme", True)),
            "in_app_orb_enabled": bool(prefs.get("in_app_orb_enabled", False)),
            "in_app_orb_size": max(38, min(90, int(prefs.get("in_app_orb_size", 56)))),
            "widget_orbs_enabled": enabled_orbs,
            "show_nonce": int(widget_show_state["nonce"]),
            "unread_reminders": unread_count,
            "latest_reminder_id": latest_rem_id,
            "latest_reminder_title": latest_rem_title,
        }

    @app.post("/widget/show", dependencies=[Depends(verifier.verify_http)])
    async def show_desktop_widget_endpoint():
        save_runtime_prefs({"desktop_widget_enabled": True})
        widget_show_state["nonce"] += 1
        cfg = _current_widget_settings()
        await ws_hub.broadcast({"type": "widget_show", "settings": cfg})
        return cfg

    @app.get("/widget/settings", dependencies=[Depends(verifier.verify_http)])
    async def get_widget_settings():
        return _current_widget_settings()

    @app.post("/widget/settings", dependencies=[Depends(verifier.verify_http)])
    async def update_widget_settings(body: WidgetSettingsBody):
        updates: dict[str, Any] = {}
        if body.desktop_widget_enabled is not None:
            updates["desktop_widget_enabled"] = bool(body.desktop_widget_enabled)
        if body.desktop_widget_size is not None:
            updates["desktop_widget_size"] = int(body.desktop_widget_size)
        if body.desktop_widget_opacity is not None:
            updates["desktop_widget_opacity"] = round(float(body.desktop_widget_opacity), 2)
        if body.desktop_widget_layout is not None:
            lay = body.desktop_widget_layout.strip().lower()
            if lay not in {"arc", "ring"}:
                raise HTTPException(status_code=400, detail="desktop_widget_layout must be 'arc' or 'ring'.")
            updates["desktop_widget_layout"] = lay
        if body.desktop_widget_auto_theme is not None:
            updates["desktop_widget_auto_theme"] = bool(body.desktop_widget_auto_theme)
        if body.in_app_orb_enabled is not None:
            updates["in_app_orb_enabled"] = bool(body.in_app_orb_enabled)
        if body.in_app_orb_size is not None:
            updates["in_app_orb_size"] = int(body.in_app_orb_size)
        if body.widget_orbs_enabled is not None:
            allowed = {"mic", "chat", "cmd", "reminders", "voice", "docx", "screen", "open"}
            filtered = [str(x) for x in body.widget_orbs_enabled if str(x) in allowed]
            if not filtered:
                raise HTTPException(status_code=400, detail="Keep at least one widget orb enabled.")
            updates["widget_orbs_enabled"] = filtered
            updates["widget_reminders_orb_hidden"] = "reminders" not in filtered
        if updates:
            save_runtime_prefs(updates)
        cfg = _current_widget_settings()
        await ws_hub.broadcast({"type": "widget_settings", "settings": cfg})
        return cfg

    @app.post("/chat/interrupt", dependencies=[Depends(verifier.verify_http)])
    async def interrupt_chat_endpoint(body: InterruptBody | None = None):
        """Immediately signal any running chat/voice turn & tool loop to stop (never blocks on chat_lock)."""
        reason = (body.reason if body else "Stopped by user. Ready for your next instruction.").strip()
        with active_task_lock:
            overlay_queue.clear()
        try:
            tts.stop()
        except Exception:
            pass
        _interrupt_live_confirmation()
        if gemini_live_session is not None and hasattr(gemini_live_session, "interrupt_active_task"):
            try:
                gemini_live_session.interrupt_active_task(reason=reason)
            except Exception:
                pass
        if active_brain is not None and hasattr(active_brain, "interrupt"):
            try:
                active_brain.interrupt(reason=reason)
            except Exception:
                pass
        await ws_hub.broadcast({
            "type": "turn_interrupted",
            "message": reason,
            "clear_approval": True,
        })
        return {"interrupted": True, "message": reason}

    @app.post("/chat/steer", dependencies=[Depends(verifier.verify_http)])
    async def steer_chat_endpoint(body: SteerBody):
        """Inject live mid-task steering without cancelling completed steps or open tabs."""
        clean = body.instruction.strip()
        if active_brain is not None and hasattr(active_brain, "engine"):
            active_brain.engine.steer(clean)
        await ws_hub.broadcast({
            "type": "voice_status",
            "message": f"Steering active task: {clean[:60]}",
        })
        return {"queued": True, "instruction": clean}

    @app.get("/pairing/qr_payload", dependencies=[Depends(verifier.verify_http)])
    async def get_qr_pairing_payload():
        """Return compact JSON payload for 1-scan QR pairing on Android (Tailscale preferred)."""
        urls = await anyio.to_thread.run_sync(_discover_lan_urls, settings.api_port)
        preferred_url = urls[0] if urls else f"http://127.0.0.1:{settings.api_port}"
        return {
            "v": 1,
            "base_url": preferred_url,
            "urls": urls,
            "api_token": verifier.expected_token,
            "label": socket.gethostname(),
        }

    @app.get("/vision/ledger", dependencies=[Depends(verifier.verify_http)])
    async def get_vision_ledger(limit: int = Query(default=10, ge=1, le=20)):
        fs = _get_or_create_frame_stream()
        return {
            "running": fs.is_running,
            "entries": fs.ledger.snapshot(limit=limit),
            "summary": fs.ledger.summary_text(limit=min(limit, 8)),
        }

    @app.post("/vision/stream", dependencies=[Depends(verifier.verify_http)])
    async def toggle_vision_stream(body: VisionStreamBody):
        fs = _get_or_create_frame_stream()
        if body.enabled:
            fs.start()
        else:
            fs.stop()
        if gemini_live_session is not None and hasattr(gemini_live_session, "set_screen_stream"):
            gemini_live_session.set_screen_stream(body.enabled)
        return {"running": fs.is_running}

    @app.get("/chat/history", dependencies=[Depends(verifier.verify_http)])
    async def get_chat_history(limit: int = Query(default=16, ge=1, le=80)):
        def _fetch_messages() -> list[dict[str, Any]]:
            conn = get_connection()
            try:
                rows = conn.execute(
                    "SELECT id, session_id, role, content, created_at FROM messages ORDER BY id DESC LIMIT ?",
                    (limit,),
                ).fetchall()
                return [dict(r) for r in reversed(rows)]
            finally:
                conn.close()

        items = await anyio.to_thread.run_sync(_fetch_messages)
        return {"messages": items}

    @app.post("/tools/summarize_browser_to_docx", dependencies=[Depends(verifier.verify_http)])
    async def summarize_browser_endpoint(body: BrowserDigestBody | None = None):
        cfg = body or BrowserDigestBody()
        try:
            from tools.web_digest import summarize_browser_to_docx

            brain_inst = _get_brain()
            res = await anyio.to_thread.run_sync(
                lambda: summarize_browser_to_docx(
                    file_toolkit=brain_inst.file_toolkit,
                    browser_toolkit=brain_inst.browser_toolkit,
                    window_toolkit=brain_inst.window_toolkit,
                    computer_toolkit=brain_inst.computer_toolkit,
                    llm_client=brain_inst.llm,
                    url=cfg.url,
                    instruction=cfg.instruction,
                    open_after=bool(cfg.open_after),
                    cdp_url=settings.chrome_cdp_url,
                )
            )
            await ws_hub.broadcast({
                "type": "voice_turn",
                "turn_id": res.get("turn_id") or uuid.uuid4().hex[:12],
                "heard": "Summarize open website to Word doc",
                "reply": (
                    f"Created Word digest: {res['title']}\n"
                    f"Saved to: {res['path']}\n\n"
                    f"{res['executive_summary']}"
                ),
                "approval_request": _pending_approval_dict(brain_inst),
                "tool_events": _enrich_tool_events([{"tool": "summarize_browser_to_docx", "result": res}]),
            })
            return res
        except ValueError as error:
            raise HTTPException(status_code=400, detail=redact_secrets(str(error))) from error
        except RuntimeError as error:
            raise HTTPException(status_code=409, detail=redact_secrets(str(error))) from error
        except Exception as error:
            raise HTTPException(status_code=500, detail=redact_secrets(str(error))) from error

    @app.post("/tools/explain_screen", dependencies=[Depends(verifier.verify_http)])
    async def explain_screen_endpoint(body: ExplainScreenBody | None = None):
        cfg = body or ExplainScreenBody()
        try:
            brain_inst = _get_brain()
            res = await anyio.to_thread.run_sync(
                lambda: brain_inst.computer_toolkit.analyze_screen(
                    question=cfg.question,
                    annotate_grid=False,
                )
            )
            analysis = str(res.get("analysis") if isinstance(res, dict) else res or "").strip()
            await ws_hub.broadcast({
                "type": "voice_turn",
                "turn_id": uuid.uuid4().hex[:12],
                "heard": "Explain my screen",
                "reply": analysis or "I analyzed your screen.",
                "approval_request": _pending_approval_dict(brain_inst),
                "tool_events": _enrich_tool_events([{"tool": "analyze_screen", "result": {"ok": True}}]),
            })
            return {"analysis": analysis, "raw": res}
        except Exception as error:
            raise HTTPException(status_code=500, detail=redact_secrets(str(error))) from error

    @app.post("/tools/open_file", dependencies=[Depends(verifier.verify_http)])
    async def open_file_endpoint(body: OpenFileBody):
        try:
            brain_inst = _get_brain()
            safe = brain_inst.file_toolkit.resolve_safe_path(body.path)
            if not safe.exists():
                raise HTTPException(status_code=404, detail=f"File not found: '{safe.name}'.")
            if hasattr(os, "startfile"):
                os.startfile(str(safe))  # type: ignore[attr-defined]
            return {"opened": True, "path": str(safe)}
        except HTTPException:
            raise
        except Exception as error:
            raise HTTPException(status_code=400, detail=redact_secrets(str(error))) from error

    @app.post("/chat", dependencies=[Depends(verifier.verify_http)])
    async def chat_endpoint(body: ChatRequest):
        async with chat_lock:
            _begin_active_task()
            try:
                t0 = time.perf_counter()
                brain_inst = _get_brain()
                fast_turn = None
                engine_obj = getattr(brain_inst, "engine", None)
                pending_fn = getattr(engine_obj, "pending_approval_info", None)
                has_pending = bool(pending_fn()) if callable(pending_fn) else False
                if not has_pending and hasattr(brain_inst, "executor"):
                    from intelligence.fast_router import FastLocalRouter

                    fast_turn = await anyio.to_thread.run_sync(
                        lambda: FastLocalRouter(brain_inst).try_execute(body.message)
                    )
                if fast_turn is not None:
                    turn = fast_turn
                    route = "fast_router"
                else:
                    turn = await anyio.to_thread.run_sync(brain_inst.chat, body.message)
                    llm = getattr(brain_inst, "llm", None)
                    route = str(getattr(llm, "last_route", None) or getattr(llm, "mode", "cloud"))
                ms = int((time.perf_counter() - t0) * 1000)
                return _serialize_turn(turn, latency_ms=ms, route=route, brain_inst=brain_inst)
            except ValueError as error:
                raise HTTPException(status_code=400, detail=redact_secrets(str(error))) from error
            except RuntimeError as error:
                raise HTTPException(status_code=409, detail=redact_secrets(str(error))) from error
            except Exception as error:
                raise HTTPException(status_code=500, detail=redact_secrets(str(error))) from error
            finally:
                _end_active_task()

    @app.get("/approvals/pending", dependencies=[Depends(verifier.verify_http)])
    async def get_pending_approval():
        pending = await anyio.to_thread.run_sync(_pending_approval_dict)
        return {"pending_approval": pending}

    @app.post("/approvals/tool", dependencies=[Depends(verifier.verify_http)])
    async def resolve_tool_approval(body: ApprovalRequestBody):
        _interrupt_live_confirmation()
        async with chat_lock:
            try:
                brain_inst = _get_brain()
                if body.approval_id:
                    cur_id = brain_inst.engine.pending_approval_id()
                    if cur_id != body.approval_id:
                        raise HTTPException(
                            status_code=409,
                            detail="That approval card is outdated — refresh to see the current pending action.",
                        )
                turn = await anyio.to_thread.run_sync(
                    brain_inst.resolve_pending_tool, body.approved
                )
                await ws_hub.broadcast({
                    "type": "approval_sync",
                    "pending_approval": _pending_approval_dict(brain_inst),
                })
                return _serialize_turn(turn, brain_inst=brain_inst)
            except HTTPException:
                raise
            except ValueError as error:
                raise HTTPException(status_code=400, detail=redact_secrets(str(error))) from error
            except RuntimeError as error:
                raise HTTPException(status_code=409, detail=redact_secrets(str(error))) from error
            except Exception as error:
                raise HTTPException(status_code=500, detail=redact_secrets(str(error))) from error

    @app.post("/jobs", status_code=status.HTTP_202_ACCEPTED, dependencies=[Depends(verifier.verify_http)])
    async def create_background_job(body: JobRequestBody):
        try:
            return job_manager.enqueue(body.prompt)
        except ValueError as error:
            raise HTTPException(status_code=400, detail=redact_secrets(str(error))) from error

    @app.get("/jobs", dependencies=[Depends(verifier.verify_http)])
    async def list_jobs(limit: int = Query(default=20, ge=1, le=200)):
        jobs = await anyio.to_thread.run_sync(BackgroundJobRepository.list_jobs, limit)
        return {"jobs": jobs}

    @app.get("/jobs/{job_id}", dependencies=[Depends(verifier.verify_http)])
    async def get_job(job_id: int):
        job = await anyio.to_thread.run_sync(BackgroundJobRepository.get_job, job_id)
        if job is None:
            raise HTTPException(status_code=404, detail="Job not found.")
        return job

    @app.get("/memories", dependencies=[Depends(verifier.verify_http)])
    async def list_memories(category: str | None = None, keyword: str | None = None):
        if keyword and keyword.strip():
            rows = await anyio.to_thread.run_sync(
                lambda: search_memories_hybrid(keyword, category=category, limit=50)
            )
            return {"memories": rows}
        rows = await anyio.to_thread.run_sync(retrieve_memory, category, keyword)
        return {"memories": [dict(r) for r in rows]}

    @app.post("/memories", dependencies=[Depends(verifier.verify_http)])
    async def create_memory_endpoint(body: MemoryCreateBody):
        res = await anyio.to_thread.run_sync(
            lambda: save_memory(
                category=body.category.strip().lower(),
                content=body.content.strip(),
                source="user_ui",
                confidence=1.0,
                memory_key=body.memory_key,
            )
        )
        if not res.get("success"):
            raise HTTPException(status_code=400, detail=res.get("message", "Could not save memory."))
        return res

    @app.put("/memories/{memory_id}", dependencies=[Depends(verifier.verify_http)])
    async def edit_memory_endpoint(memory_id: int, body: MemoryUpdateBody):
        res = await anyio.to_thread.run_sync(update_memory, memory_id, body.content.strip())
        if not res.get("success"):
            raise HTTPException(status_code=404, detail=res.get("message", "Memory not found."))
        return res

    @app.delete("/memories/{memory_id}", dependencies=[Depends(verifier.verify_http)])
    async def remove_memory(memory_id: int):
        res = await anyio.to_thread.run_sync(delete_memory, memory_id)
        if not res.get("success"):
            raise HTTPException(status_code=404, detail=res.get("message", "Not found"))
        return res

    @app.get("/desktop/peek", dependencies=[Depends(verifier.verify_http)])
    async def desktop_peek(max_width: int = Query(default=1024, ge=320, le=1920), quality: int = Query(default=70, ge=35, le=90)):
        """Return an on-demand privacy-blacked JPEG snapshot of the primary desktop screen."""
        def _capture_peek() -> tuple[bytes, str, int]:
            from PIL import Image
            import mss
            from tools.computer_tools import (
                _apply_privacy_blackout,
                _encode_jpeg_bytes,
                ensure_dpi_aware,
                get_active_window_title,
            )

            ensure_dpi_aware()
            with mss.mss() as sct:
                mon = sct.monitors[1] if len(sct.monitors) > 1 else sct.monitors[0]
                raw = sct.grab(mon)
                img = Image.frombytes("RGB", raw.size, raw.bgra, "raw", "BGRX")
                sw, sh = img.size
                masked, hidden = _apply_privacy_blackout(img, sw, sh)
                if sw > max_width:
                    ratio = max_width / float(sw)
                    masked = masked.resize((max_width, max(1, int(sh * ratio))), Image.Resampling.LANCZOS)
                jpg = _encode_jpeg_bytes(masked, quality=quality)
                title = get_active_window_title() or "Desktop"
                return jpg, title, int(hidden)

        try:
            jpg_bytes, title, hidden_cnt = await anyio.to_thread.run_sync(_capture_peek)
            return Response(
                content=jpg_bytes,
                media_type="image/jpeg",
                headers={
                    "Cache-Control": "no-store",
                    "X-Brady-Window": re.sub(r"[^\x20-\x7e]", "", title)[:120],
                    "X-Brady-Hidden-Private": str(hidden_cnt),
                },
            )
        except Exception as error:
            raise HTTPException(status_code=500, detail=redact_secrets(str(error))) from error

    @app.post("/desktop/trackpad", dependencies=[Depends(verifier.verify_http)])
    async def desktop_trackpad(body: TrackpadActionBody):
        """Remote mobile trackpad control respecting PhysicalInputGuard and sensitive window checks."""
        from core.safety import is_sensitive_window_title

        act = body.action.strip().lower()
        if act not in {"click", "double_click", "right_click", "move", "scroll", "type"}:
            raise HTTPException(status_code=400, detail="Unsupported trackpad action.")

        def _perform() -> dict[str, Any]:
            brain_inst = _get_brain()
            gui = getattr(brain_inst, "gui_toolkit", None)
            if gui is None:
                raise RuntimeError("GUI toolkit unavailable.")
            from tools.computer_tools import ensure_dpi_aware, get_active_window_title

            ensure_dpi_aware()
            active_title = get_active_window_title() or ""
            if act == "type" and is_sensitive_window_title(active_title):
                raise PermissionError(f"Typing blocked on sensitive window '{active_title[:60]}'.")

            guard = input_guard_holder.get("guard")
            if guard is not None:
                guard.set_agent_acting(True)
            try:
                import pyautogui

                sw, sh = pyautogui.size()
                if act in {"click", "double_click", "right_click"}:
                    if body.x_norm is None or body.y_norm is None:
                        raise ValueError("x_norm and y_norm are required for click actions.")
                    tx = max(0, min(sw - 1, int(body.x_norm * sw)))
                    ty = max(0, min(sh - 1, int(body.y_norm * sh)))
                    btn = "right" if act == "right_click" else ("double" if act == "double_click" else "tap")
                    gui.click_at(tx, ty, button=btn)
                    return {"ok": True, "action": act, "x": tx, "y": ty, "button": btn}
                if act == "move":
                    pyautogui.moveRel(int(body.dx), int(body.dy), duration=0.02)
                    cx, cy = pyautogui.position()
                    return {"ok": True, "action": act, "x": int(cx), "y": int(cy)}
                if act == "scroll":
                    raw_dy = int(body.dy)
                    clicks = max(-20, min(20, raw_dy if -20 <= raw_dy <= 20 and raw_dy != 0 else int(raw_dy / 100) or -3))
                    gui.scroll(clicks)
                    return {"ok": True, "action": act, "clicks": clicks}
                if act == "type":
                    txt = (body.text or "").strip()
                    if not txt:
                        raise ValueError("text is required for type action.")
                    if body.press_enter and any(
                        tok in active_title.lower()
                        for tok in ("whatsapp", "gmail", "outlook", "discord", "slack", "telegram", "instagram", "messenger", "teams", "messages")
                    ):
                        raise PermissionError("Pressing Enter in messaging/mail windows requires desktop confirmation.")
                    gui.type_text(txt)
                    if body.press_enter:
                        gui.press_hotkey(["enter"])
                    return {"ok": True, "action": act, "length": len(txt)}
                raise ValueError("Unsupported action.")
            finally:
                if guard is not None:
                    guard.set_agent_acting(False)

        try:
            return await anyio.to_thread.run_sync(_perform)
        except PermissionError as error:
            raise HTTPException(status_code=403, detail=redact_secrets(str(error))) from error
        except ValueError as error:
            raise HTTPException(status_code=400, detail=redact_secrets(str(error))) from error
        except Exception as error:
            raise HTTPException(status_code=500, detail=redact_secrets(str(error))) from error

    @app.get("/skills", dependencies=[Depends(verifier.verify_http)])
    async def list_skills_endpoint(q: str | None = None):
        brain_inst = _get_brain()
        items = await anyio.to_thread.run_sync(lambda: brain_inst.skill_store.list_skills(query=q))
        return {"skills": items}

    @app.post("/skills", dependencies=[Depends(verifier.verify_http)])
    async def create_skill_endpoint(body: SkillCreateBody):
        brain_inst = _get_brain()
        try:
            return await anyio.to_thread.run_sync(
                lambda: brain_inst.skill_store.save_skill(
                    name=body.name,
                    steps=body.steps,
                    trigger_phrase=body.trigger_phrase,
                    description=body.description,
                )
            )
        except ValueError as error:
            raise HTTPException(status_code=400, detail=redact_secrets(str(error))) from error

    @app.post("/skills/{skill_id}/run", dependencies=[Depends(verifier.verify_http)])
    async def run_skill_endpoint(skill_id: str, body: SkillRunBody | None = None):
        brain_inst = _get_brain()
        params = body.params if body is not None else {}
        res = await anyio.to_thread.run_sync(
            lambda: brain_inst.skill_store.run_skill(skill_id, brain_inst.executor, params=params)
        )
        return res

    @app.delete("/skills/{skill_id}", dependencies=[Depends(verifier.verify_http)])
    async def delete_skill_endpoint(skill_id: str):
        brain_inst = _get_brain()
        res = await anyio.to_thread.run_sync(brain_inst.skill_store.delete_skill, skill_id)
        if not res.get("deleted"):
            raise HTTPException(status_code=404, detail=res.get("message", "Skill not found."))
        return res

    @app.get("/recall/search", dependencies=[Depends(verifier.verify_http)])
    async def recall_search_endpoint(q: str = "", limit: int = Query(default=25, ge=1, le=100)):
        brain_inst = _get_brain()
        events = await anyio.to_thread.run_sync(
            lambda: brain_inst.recall_lite.search_timeline(query=q, limit=limit)
        )
        return {"events": events}

    @app.delete("/recall", dependencies=[Depends(verifier.verify_http)])
    async def recall_clear_endpoint():
        brain_inst = _get_brain()
        deleted = await anyio.to_thread.run_sync(brain_inst.recall_lite.clear_all)
        return {"cleared": True, "deleted_count": deleted}

    @app.get("/traces/recent", dependencies=[Depends(verifier.verify_http)])
    async def recent_traces_endpoint(limit: int = Query(default=50, ge=1, le=200)):
        """Flight Recorder summary combining recent audit_logs timings & TaskStateLedger."""
        def _build_traces() -> dict[str, Any]:
            rows = _fetch_audit_logs(limit=limit)
            durations = [float(r["duration_ms"]) for r in rows if isinstance(r.get("duration_ms"), (int, float)) and r["duration_ms"] >= 0]
            durations_sorted = sorted(durations)
            avg_ms = round(sum(durations) / len(durations), 1) if durations else 0.0
            p95_ms = round(durations_sorted[min(len(durations_sorted) - 1, int(len(durations_sorted) * 0.95))], 1) if durations_sorted else 0.0
            errors = sum(1 for r in rows if r.get("decision") == "error")
            loop_blocks = sum(1 for r in rows if r.get("decision") == "loop_blocked")
            approvals = sum(1 for r in rows if r.get("decision") == "approval_required")
            brain_inst = _get_brain()
            t_state = brain_inst.task_state.snapshot() if getattr(brain_inst, "task_state", None) is not None else {}
            return {
                "count": len(rows),
                "avg_duration_ms": avg_ms,
                "p95_duration_ms": p95_ms,
                "error_count": errors,
                "loop_blocked_count": loop_blocks,
                "approval_count": approvals,
                "task_state": t_state,
                "traces": rows,
            }

        return await anyio.to_thread.run_sync(_build_traces)

    @app.get("/preferences/pending", dependencies=[Depends(verifier.verify_http)])
    async def list_pending_preferences():
        items = await anyio.to_thread.run_sync(_fetch_pending_preferences)
        return {"pending_preferences": items}

    @app.post("/preferences/{pending_id}", dependencies=[Depends(verifier.verify_http)])
    async def resolve_preference(pending_id: int, body: PreferenceResolveBody):
        answer = body.confirmation.strip().lower()
        if answer in {"later", "skip"}:
            return {"status": "deferred", "message": "Preference left pending for later."}
        res = await anyio.to_thread.run_sync(
            resolve_pending_preference, pending_id, body.confirmation
        )
        if "message" not in res:
            res = {**res, "message": f"Preference {res.get('status', 'updated')}."}
        return res

    @app.get("/projects", dependencies=[Depends(verifier.verify_http)])
    async def list_projects(status_filter: str = "active"):
        items = await anyio.to_thread.run_sync(ProjectRepository.list_projects, status_filter)
        return {"projects": items}

    @app.get("/tasks", dependencies=[Depends(verifier.verify_http)])
    async def list_tasks(status_filter: str | None = "pending"):
        items = await anyio.to_thread.run_sync(TaskRepository.list_tasks, status_filter)
        return {"tasks": items}

    @app.post("/tasks/{task_id}/complete", dependencies=[Depends(verifier.verify_http)])
    async def complete_task(task_id: int):
        ok = await anyio.to_thread.run_sync(TaskRepository.update_task_status, task_id, "completed")
        if not ok:
            raise HTTPException(status_code=404, detail="Task not found.")
        return {"success": True, "task_id": task_id, "status": "completed"}

    @app.get("/reminders", dependencies=[Depends(verifier.verify_http)])
    async def list_reminders():
        items = await anyio.to_thread.run_sync(ReminderRepository.list_pending_reminders)
        triggered = await anyio.to_thread.run_sync(ReminderRepository.list_triggered_reminders, 30)
        return {
            "reminders": items,
            "triggered": triggered,
            "unread_count": len(triggered),
        }

    @app.post("/reminders", dependencies=[Depends(verifier.verify_http)])
    async def create_reminder_endpoint(body: ReminderCreateBody):
        if body.remind_at:
            target_iso = body.remind_at.strip()
        elif body.minutes_from_now is not None:
            target_iso = (datetime.now(timezone.utc) + timedelta(minutes=int(body.minutes_from_now))).isoformat()
        else:
            target_iso = (datetime.now(timezone.utc) + timedelta(minutes=15)).isoformat()
        try:
            rem_id = await anyio.to_thread.run_sync(
                ReminderRepository.create_reminder, body.title.strip(), target_iso
            )
        except ValueError as error:
            raise HTTPException(status_code=400, detail=redact_secrets(str(error))) from error
        payload = await _broadcast_reminder_sync()
        return {"success": True, "id": rem_id, "remind_at": target_iso, **payload}

    @app.post("/reminders/ack_all", dependencies=[Depends(verifier.verify_http)])
    async def ack_all_reminders_endpoint():
        count = await anyio.to_thread.run_sync(ReminderRepository.acknowledge_all_triggered)
        payload = await _broadcast_reminder_sync()
        return {"success": True, "acknowledged": count, **payload}

    @app.post("/reminders/{reminder_id}/ack", dependencies=[Depends(verifier.verify_http)])
    async def ack_reminder_endpoint(reminder_id: int):
        ok = await anyio.to_thread.run_sync(ReminderRepository.acknowledge_reminder, reminder_id)
        if not ok:
            raise HTTPException(status_code=404, detail="Reminder not found.")
        payload = await _broadcast_reminder_sync()
        return {"success": True, "reminder_id": reminder_id, "status": "acknowledged", **payload}

    @app.post("/reminders/{reminder_id}/snooze", dependencies=[Depends(verifier.verify_http)])
    async def snooze_reminder_endpoint(reminder_id: int, body: ReminderSnoozeBody | None = None):
        mins = body.minutes if body is not None else 10
        updated = await anyio.to_thread.run_sync(ReminderRepository.snooze_reminder, reminder_id, mins)
        if updated is None:
            raise HTTPException(status_code=404, detail="Active reminder not found.")
        payload = await _broadcast_reminder_sync()
        return {"success": True, "reminder": updated, **payload}

    @app.post("/reminders/{reminder_id}/cancel", dependencies=[Depends(verifier.verify_http)])
    async def cancel_reminder(reminder_id: int):
        ok = await anyio.to_thread.run_sync(ReminderRepository.cancel_reminder, reminder_id)
        if not ok:
            raise HTTPException(status_code=404, detail="Pending reminder not found.")
        await _broadcast_reminder_sync()
        return {"success": True, "reminder_id": reminder_id, "status": "cancelled"}

    @app.get("/audit", dependencies=[Depends(verifier.verify_http)])
    async def list_audit(limit: int = Query(default=30, ge=1, le=200)):
        items = await anyio.to_thread.run_sync(_fetch_audit_logs, limit)
        return {"audit_logs": items}

    @app.get("/speaker/status", dependencies=[Depends(verifier.verify_http)])
    async def speaker_status(label: str = "owner"):
        clean_label = (label or "owner").strip() or "owner"
        info = await anyio.to_thread.run_sync(auth_engine.get_status, clean_label)
        info["neural_model_ready"] = await anyio.to_thread.run_sync(is_neural_speaker_model_ready)
        return info

    @app.post("/speaker/enroll/mic", dependencies=[Depends(verifier.verify_http)])
    async def enroll_speaker_from_mic(body: MicEnrollBody | None = None):
        cfg = body or MicEnrollBody()
        loop = asyncio.get_running_loop()

        def _emit_ws(msg: str) -> None:
            voice_state["last_status"] = msg
            asyncio.run_coroutine_threadsafe(
                ws_hub.broadcast({"type": "voice_status", "message": msg}),
                loop,
            )

        def _record_and_enroll() -> dict[str, Any]:
            if auth_engine.active_engine_label() != "neural_campplus_512":
                try:
                    import importlib.util

                    if importlib.util.find_spec("sherpa_onnx") is not None:
                        if not is_neural_speaker_model_ready():
                            _emit_ws("Downloading 512-dim CAM++ neural speaker model...")
                            ensure_neural_speaker_model()
                        if is_neural_speaker_model_ready():
                            auth_engine.embedder = extract_neural_wav_voiceprint
                except Exception:
                    pass

            if auth_engine.has_enrolled_profile("owner"):
                raise PermissionError(
                    "An owner voiceprint is already enrolled. Delete it first before re-enrolling."
                )

            prompts = [
                "Hey Brady, what is on my schedule today?",
                "Hey Brady, open Chrome and check my tasks.",
                "Hey Brady, take a photo and save it.",
                "Hey Brady, remind me to review my code tonight.",
                "I am your owner, verify my voiceprint now.",
            ][: cfg.phrases]

            samples: list[bytes] = []
            for idx, phrase in enumerate(prompts, start=1):
                for attempt in range(2):
                    _emit_ws(f"Enroll {idx}/{len(prompts)}: Say \"{phrase}\"")
                    wav_bytes: bytes | None = None
                    if vad_recorder is not None:
                        wav_bytes = vad_recorder()
                    else:
                        try:
                            wav_bytes = record_vad_utterance_wav(
                                silence_seconds=0.65,
                                listen_timeout_seconds=12.0,
                                max_utterance_seconds=10.0,
                            )
                        except Exception:
                            wav_bytes = None
                        if not wav_bytes:
                            wav_bytes = (mic_recorder or record_microphone_wav)(duration_seconds=3.5)
                    if not wav_bytes:
                        if attempt == 1:
                            raise ValueError(f"No speech captured for phrase {idx}/{len(prompts)}.")
                        continue
                    try:
                        auth_engine.embedder(wav_bytes)
                        samples.append(wav_bytes)
                        break
                    except ValueError:
                        if attempt == 1:
                            raise
                        _emit_ws(f"Phrase {idx}/{len(prompts)} was unclear — please repeat.")

            result = auth_engine.enroll_owner(
                samples,
                label="owner",
                passphrase=cfg.passphrase,
                verify_existing=False,
            )
            _emit_ws(
                f"Voiceprint enrolled ({result['engine']}, {result['sample_count']} samples, threshold={result['threshold']:.2f})."
            )
            return result

        try:
            return await anyio.to_thread.run_sync(_record_and_enroll)
        except PermissionError as error:
            raise HTTPException(status_code=403, detail=redact_secrets(str(error))) from error
        except ValueError as error:
            raise HTTPException(status_code=400, detail=redact_secrets(str(error))) from error
        except Exception as error:
            raise HTTPException(status_code=500, detail=redact_secrets(str(error))) from error

    @app.get("/network/info", dependencies=[Depends(verifier.verify_http)])
    async def get_network_info():
        return {
            "api_host": settings.api_host,
            "api_port": settings.api_port,
            "lan_urls": _discover_lan_urls(settings.api_port),
            "firewall_rule_cmd": (
                f'New-NetFirewallRule -DisplayName "Brady Core API (TCP {settings.api_port})" '
                f'-Direction Inbound -Protocol TCP -LocalPort {settings.api_port} -Action Allow -Profile Any'
            ),
        }

    @app.get("/brain/status", dependencies=[Depends(verifier.verify_http)])
    async def get_brain_status():
        llm = getattr(_get_brain(), "llm", None)
        status_fn = getattr(llm, "status", None)
        if callable(status_fn):
            return await anyio.to_thread.run_sync(status_fn)
        return {
            "brain_mode": "cloud",
            "prefer_local_vision": False,
            "cloud_model": getattr(llm, "model", settings.default_model),
            "local_url": settings.local_llm_url,
            "local_vlm_model": settings.local_vlm_model,
            "local_server": {"available": False, "backend": "none", "models": []},
        }

    @app.get("/voice/status", dependencies=[Depends(verifier.verify_http)])
    async def get_voice_status():
        gemini_alive = bool(gemini_live_session is not None and gemini_live_session.is_running)
        whisper_alive = bool(live_thread is not None and live_thread.is_alive() and voice_state["live_running"])
        alive = gemini_alive or whisper_alive
        if not alive:
            voice_state["live_running"] = False
        llm = getattr(_get_brain(), "llm", None)
        stt_cur = (
            getattr(stt_instance, "model_name", preferred_stt_model)
            if stt_instance is not None
            else preferred_stt_model
        )
        tts_prov = getattr(tts, "provider", "edge")
        cloud_obj = getattr(llm, "cloud", None)
        local_obj = getattr(llm, "local", None)
        cur_cloud_model = str(
            getattr(cloud_obj, "model", None) or getattr(llm, "model", settings.default_model)
        )
        cur_live_model = str(saved_prefs.get("gemini_live_model") or settings.gemini_live_model)
        return {
            "live_running": alive,
            "live_engine": str(voice_state.get("live_engine", "whisper")),
            "gemini_live_model": cur_live_model,
            "gemini_live_models": [
                "gemini-3.1-flash-live-preview",
                "gemini-3.8-live",
                "gemini-4-live",
                "gemini-2.5-flash-native-audio-latest",
            ],
            "speak_replies": bool(voice_state["speak_replies"]),
            "voice_reply_mode": str(voice_state.get("voice_reply_mode", "smart")),
            "voice_reply_modes": ["smart", "always", "off"],
            "wake_word_enabled": bool(voice_state["wake_word_enabled"]),
            "tts_voice": tts.preset_name if tts.preset_name != "custom" else tts.voice,
            "tts_provider": tts_prov,
            "fast_tts": tts_prov in {"fast", "sapi", "piper"},
            "stt_model": stt_cur,
            "stt_models": ["small", "medium", "tiny.en", "base.en", "small.en"],
            "brain_mode": getattr(llm, "mode", "cloud"),
            "cloud_model": cur_cloud_model,
            "cloud_models": [
                "gemini-3.1-flash-lite",
                "gemini-3.5-flash-lite",
                "gemini-3.6-flash",
                "gemini-3.8-flash",
            ],
            "prefer_local_vision": bool(getattr(llm, "prefer_local_vision", False)),
            "local_vlm_model": getattr(local_obj, "model", settings.local_vlm_model),
            "local_chat_model": getattr(local_obj, "chat_model", settings.local_chat_model) or "",
            "tts_presets": sorted(POPULAR_EDGE_VOICES.keys()),
            "speaker_enrolled": await anyio.to_thread.run_sync(auth_engine.has_enrolled_profile, "owner"),
            "lan_urls": _discover_lan_urls(settings.api_port),
            "last_heard": voice_state["last_heard"],
            "last_status": voice_state["last_status"],
        }

    @app.post("/voice/settings", dependencies=[Depends(verifier.verify_http)])
    async def update_voice_settings(body: VoiceSettingsBody):
        nonlocal preferred_stt_model, gemini_live_session
        to_persist: dict[str, Any] = {}
        llm = getattr(_get_brain(), "llm", None)

        requested_mode = body.brain_mode.strip().lower() if (body.brain_mode is not None and body.brain_mode.strip()) else None
        if requested_mode is not None and requested_mode not in {"local", "hybrid", "cloud"}:
            raise HTTPException(status_code=400, detail="brain_mode must be 'local', 'hybrid', or 'cloud'.")
        effective_mode = requested_mode or str(getattr(llm, "mode", "hybrid")).lower()
        requested_eng = body.live_engine.strip().lower() if (body.live_engine is not None and body.live_engine.strip()) else None
        if requested_eng is not None and requested_eng not in {"whisper", "gemini_live"}:
            raise HTTPException(status_code=400, detail="live_engine must be 'whisper' or 'gemini_live'.")
        if requested_eng == "gemini_live" and effective_mode == "local":
            raise HTTPException(
                status_code=400,
                detail="Gemini Live requires Cloud or Hybrid mode (cannot run in 100% Local offline mode).",
            )

        if requested_mode is not None:
            clean_mode = requested_mode
            set_mode_fn = getattr(llm, "set_mode", None)
            if callable(set_mode_fn):
                set_mode_fn(clean_mode)
            to_persist["brain_mode"] = clean_mode

            # Apply coherent mode profile defaults unless explicitly overridden in the same request
            if clean_mode == "local":
                if body.prefer_local_vision is None and hasattr(llm, "prefer_local_vision"):
                    llm.prefer_local_vision = True
                    to_persist["prefer_local_vision"] = True
                if body.fast_tts is None:
                    set_prov_fn = getattr(tts, "set_provider", None)
                    if callable(set_prov_fn):
                        set_prov_fn("fast")
                    to_persist["fast_tts"] = True
                if body.live_engine is None:
                    voice_state["live_engine"] = "whisper"
                    to_persist["live_engine"] = "whisper"
                if gemini_live_session is not None:
                    await anyio.to_thread.run_sync(gemini_live_session.stop)
                    gemini_live_session = None
            elif clean_mode in {"cloud", "hybrid"}:
                if body.prefer_local_vision is None and hasattr(llm, "prefer_local_vision"):
                    llm.prefer_local_vision = False
                    to_persist["prefer_local_vision"] = False

        if body.speak_replies is not None:
            voice_state["speak_replies"] = bool(body.speak_replies)
            to_persist["speak_replies"] = bool(body.speak_replies)
        if body.voice_reply_mode is not None and body.voice_reply_mode.strip():
            clean_rm = body.voice_reply_mode.strip().lower()
            if clean_rm not in {"smart", "always", "off"}:
                raise HTTPException(status_code=400, detail="voice_reply_mode must be 'smart', 'always', or 'off'.")
            voice_state["voice_reply_mode"] = clean_rm
            to_persist["voice_reply_mode"] = clean_rm
            if gemini_live_session is not None and hasattr(gemini_live_session, "voice_reply_mode"):
                gemini_live_session.voice_reply_mode = clean_rm
        if body.wake_word_enabled is not None:
            voice_state["wake_word_enabled"] = bool(body.wake_word_enabled)
            to_persist["wake_word_enabled"] = bool(body.wake_word_enabled)
        if body.tts_voice is not None and body.tts_voice.strip():
            tts.set_voice(body.tts_voice.strip())
            to_persist["tts_voice"] = tts.preset_name if tts.preset_name != "custom" else tts.voice
        if body.fast_tts is not None:
            set_prov_fn = getattr(tts, "set_provider", None)
            if callable(set_prov_fn):
                set_prov_fn("fast" if body.fast_tts else "edge")
            to_persist["fast_tts"] = bool(body.fast_tts)
        if body.live_engine is not None and body.live_engine.strip():
            clean_eng = body.live_engine.strip().lower()
            if clean_eng not in {"whisper", "gemini_live"}:
                raise HTTPException(status_code=400, detail="live_engine must be 'whisper' or 'gemini_live'.")
            if clean_eng == "gemini_live" and str(getattr(llm, "mode", "hybrid")).lower() == "local":
                raise HTTPException(
                    status_code=400,
                    detail="Gemini Live requires Cloud or Hybrid mode (cannot run in 100% Local offline mode).",
                )
            voice_state["live_engine"] = clean_eng
            to_persist["live_engine"] = clean_eng
        if body.gemini_live_model is not None and body.gemini_live_model.strip():
            clean_lm = body.gemini_live_model.strip()
            saved_prefs["gemini_live_model"] = clean_lm
            to_persist["gemini_live_model"] = clean_lm
        if body.stt_model is not None and body.stt_model.strip():
            preferred_stt_model = body.stt_model.strip()
            stt_obj = _get_local_stt()
            set_stt_fn = getattr(stt_obj, "set_model", None)
            if callable(set_stt_fn):
                set_stt_fn(preferred_stt_model)
            to_persist["stt_model"] = preferred_stt_model
        if body.cloud_model is not None and body.cloud_model.strip():
            clean_cm = body.cloud_model.strip()
            cloud_obj = getattr(llm, "cloud", None)
            if callable(getattr(cloud_obj, "set_model", None)):
                cloud_obj.set_model(clean_cm)
            elif hasattr(cloud_obj, "model"):
                cloud_obj.model = clean_cm
            to_persist["cloud_model"] = clean_cm
        if body.prefer_local_vision is not None and hasattr(llm, "prefer_local_vision"):
            llm.prefer_local_vision = bool(body.prefer_local_vision)
            to_persist["prefer_local_vision"] = bool(body.prefer_local_vision)
        if body.local_vlm_model is not None and body.local_vlm_model.strip():
            local_obj = getattr(llm, "local", None)
            if local_obj is not None:
                local_obj.model = body.local_vlm_model.strip()
                if callable(getattr(local_obj, "invalidate_probe_cache", None)):
                    local_obj.invalidate_probe_cache()
            to_persist["local_vlm_model"] = body.local_vlm_model.strip()
        if body.local_chat_model is not None:
            clean_lcm = body.local_chat_model.strip()
            local_obj = getattr(llm, "local", None)
            if local_obj is not None:
                local_obj.chat_model = clean_lcm
                if callable(getattr(local_obj, "invalidate_probe_cache", None)):
                    local_obj.invalidate_probe_cache()
            to_persist["local_chat_model"] = clean_lcm
        if to_persist:
            save_runtime_prefs(to_persist)
        status_payload = await get_voice_status()
        await ws_hub.broadcast({
            "type": "voice_status",
            "message": voice_state["last_status"],
            "speak_replies": status_payload["speak_replies"],
            "wake_word_enabled": status_payload["wake_word_enabled"],
            "live_running": status_payload["live_running"],
        })
        return status_payload

    @app.post("/voice/preview", dependencies=[Depends(verifier.verify_http)])
    async def preview_tts_voice(body: VoiceSettingsBody | None = None):
        if body is not None and body.tts_voice is not None and body.tts_voice.strip():
            tts.set_voice(body.tts_voice.strip())
        if body is not None and body.fast_tts is not None:
            set_prov_fn = getattr(tts, "set_provider", None)
            if callable(set_prov_fn):
                set_prov_fn("fast" if body.fast_tts else "edge")
        preset = tts.preset_name if tts.preset_name != "custom" else tts.voice
        sample = f"I am Brady, speaking in the {preset.replace('_', ' ')} voice style."
        played = bool(await anyio.to_thread.run_sync(tts.speak, sample))
        return {"played": played, "voice": preset, "provider": getattr(tts, "provider", "edge"), "sample": sample}

    async def _run_single_voice_bytes(
        audio_bytes: bytes,
        speak_flag: bool,
        suppress_noise: bool = False,
        out_meta: dict[str, Any] | None = None,
        progress_cb: Any | None = None,
        abort_check: Callable[[], bool] | None = None,
        require_wake_word_override: bool | None = None,
    ) -> dict[str, Any]:
        _begin_active_task()
        try:
            return await _run_single_voice_bytes_impl(
                audio_bytes,
                speak_flag,
                suppress_noise=suppress_noise,
                out_meta=out_meta,
                progress_cb=progress_cb,
                abort_check=abort_check,
                require_wake_word_override=require_wake_word_override,
            )
        finally:
            _end_active_task()

    async def _run_overlay_text_command(cmd_text: str, speak_flag: bool) -> dict[str, Any]:
        clean = (cmd_text or "").strip()
        if not clean:
            return {"reply": "", "tool_events": [], "approval_request": None}
        async with chat_lock:
            _begin_active_task()
            try:
                t0 = time.perf_counter()
                brain_inst = _get_brain()
                assistant = _build_assistant()
                turn = None
                route = None
                from intelligence.fast_router import FastLocalRouter

                fast_turn = await anyio.to_thread.run_sync(
                    lambda: FastLocalRouter(brain_inst).try_execute(clean)
                )
                if fast_turn is not None:
                    turn = fast_turn
                    route = "fast_router"
                else:
                    turn = await anyio.to_thread.run_sync(brain_inst.chat, clean)
                    llm_obj = getattr(brain_inst, "llm", None)
                    route = str(getattr(llm_obj, "last_route", None) or getattr(llm_obj, "mode", "cloud"))
                fin = assistant.finalize_voice_turn(turn, speak_reply=False)
                should_speak, skip_reason = should_speak_turn(
                    turn,
                    speak_replies=bool(speak_flag),
                    reply_mode=str(voice_state.get("voice_reply_mode", "smart")),
                )
                ms = int((time.perf_counter() - t0) * 1000)
                payload = {
                    "type": "voice_turn",
                    "turn_id": uuid.uuid4().hex[:12],
                    "heard": clean,
                    "spoken_text": fin.spoken_text,
                    "tts_played": False,
                    "tts_skipped_reason": None if should_speak else skip_reason,
                    **_serialize_turn(turn, latency_ms=ms, route=route, brain_inst=brain_inst),
                }
                await ws_hub.broadcast(payload)
            finally:
                _end_active_task()
        if should_speak and payload.get("spoken_text"):
            played = bool(await anyio.to_thread.run_sync(tts.speak, str(payload["spoken_text"])))
            payload["tts_played"] = played
        return payload

    async def _run_single_voice_bytes_impl(
        audio_bytes: bytes,
        speak_flag: bool,
        suppress_noise: bool = False,
        out_meta: dict[str, Any] | None = None,
        progress_cb: Any | None = None,
        abort_check: Callable[[], bool] | None = None,
        require_wake_word_override: bool | None = None,
    ) -> dict[str, Any]:
        nonlocal live_follow_up_until
        statuses: list[str] = []
        turn_heard = ""
        pending_cancelled_notice = False
        precomputed_auth: tuple[bool, str, float] | None = None
        precomputed_transcript: str | None = None
        payload_to_broadcast: dict[str, Any] | None = None
        spoken_text_to_play = ""
        should_speak_now = False
        wake_status_to_broadcast: dict[str, Any] | None = None

        def _collect_status(msg: str) -> None:
            nonlocal turn_heard
            statuses.append(msg)
            voice_state["last_status"] = msg
            if msg.startswith("[Heard] "):
                turn_heard = msg[8:].strip()
                voice_state["last_heard"] = turn_heard
                voice_state["last_status"] = f"Heard: {turn_heard} — processing..."
                if callable(progress_cb):
                    try:
                        progress_cb(voice_state["last_status"])
                    except Exception:
                        pass

        async with chat_lock:
            if callable(abort_check) and abort_check():
                return {
                    "type": "voice_ignored",
                    "heard": "",
                    "statuses": statuses,
                    "spoken_text": "",
                    "tts_played": False,
                    "reply": "",
                    "tool_rounds": 0,
                    "tool_events": [],
                    "hit_limit": False,
                    "approval_request": None,
                }
            t0 = time.perf_counter()
            assistant = _build_assistant()
            if require_wake_word_override is not None:
                assistant.wake_word_enabled = bool(require_wake_word_override)
            assistant._active_until = live_follow_up_until
            brain_inst = _get_brain()

            # Prevent stuck Tier-2 pending approvals from blocking future voice turns:
            # resolve clear yes/no (with relaxed threshold for short non-power confirmations),
            # ignore low-sim room noise without wiping context, and keep context note if superseded.
            if getattr(brain_inst.engine, "_pending_batch", None) is not None:
                pending_req = brain_inst.engine._pending_batch.pending_call
                pending_tool = getattr(pending_req, "name", None)
                pending_args = dict(getattr(pending_req, "args", {}) or {})
                expected_act = str(pending_args.get("action", "")).lower() if pending_tool == "power_action" else None
                confirm_thresh = assistant._confirmation_threshold(
                    strict_tool=pending_tool, expected_action=expected_act
                )
                ok_auth, _, sim_score = assistant._verify_audio_speaker_with_score(
                    audio_bytes, threshold_override=confirm_thresh
                )
                if not ok_auth and suppress_noise and sim_score < 0.22:
                    return {
                        "type": "voice_ignored",
                        "heard": "",
                        "statuses": statuses,
                        "spoken_text": "",
                        "tts_played": False,
                        "reply": "",
                        "tool_rounds": 0,
                        "tool_events": [],
                        "hit_limit": False,
                        "approval_request": _pending_approval_dict(brain_inst),
                    }
                if ok_auth:
                    precomputed_auth = (True, "", sim_score)
                    try:
                        maybe_choice_text = await anyio.to_thread.run_sync(
                            assistant.transcribe_audio, audio_bytes, "audio/wav"
                        )
                        precomputed_transcript = maybe_choice_text
                    except Exception:
                        maybe_choice_text = ""
                    parsed_choice = parse_spoken_approval(
                        maybe_choice_text,
                        strict_tool=pending_tool,
                        expected_action=expected_act,
                    )
                    if parsed_choice is not None:
                        turn_heard = maybe_choice_text.strip()
                        resolved_turn = await anyio.to_thread.run_sync(
                            brain_inst.resolve_pending_tool, parsed_choice
                        )
                        if out_meta is not None:
                            out_meta["approval_id"] = brain_inst.engine.pending_approval_id()
                        fin_resolved = assistant.finalize_voice_turn(resolved_turn, speak_reply=False)
                        spoken_text_to_play = fin_resolved.spoken_text
                        should_speak_now, skip_reason = should_speak_turn(
                            resolved_turn,
                            speak_replies=bool(speak_flag),
                            reply_mode=str(voice_state.get("voice_reply_mode", "smart")),
                        )
                        payload_to_broadcast = {
                            "type": "voice_turn",
                            "turn_id": uuid.uuid4().hex[:12],
                            "heard": turn_heard,
                            "statuses": statuses,
                            "spoken_text": spoken_text_to_play,
                            "tts_played": False,
                            "tts_skipped_reason": None if should_speak_now else skip_reason,
                            **_serialize_turn(resolved_turn, brain_inst=brain_inst),
                        }
                        await ws_hub.broadcast(payload_to_broadcast)
                    else:
                        brain_inst.cancel_pending_tool(
                            context_note=(
                                f"I had asked for permission to run '{pending_tool}', "
                                "but moved on when you started a new request."
                            )
                        )
                        pending_cancelled_notice = True
                else:
                    if suppress_noise:
                        return {
                            "type": "voice_ignored",
                            "heard": "",
                            "statuses": statuses,
                            "spoken_text": "",
                            "tts_played": False,
                            "reply": "",
                            "tool_rounds": 0,
                            "tool_events": [],
                            "hit_limit": False,
                            "approval_request": _pending_approval_dict(brain_inst),
                        }
                    brain_inst.cancel_pending_tool(
                        context_note=(
                            f"I had asked for permission to run '{pending_tool}', "
                            "but cancelled it after an unverified voice turn."
                        )
                    )
                    pending_cancelled_notice = True

            if payload_to_broadcast is None:
                voice_res = await anyio.to_thread.run_sync(
                    lambda: assistant.handle_voice_bytes(
                        audio_bytes,
                        "audio/wav",
                        "Listen to the user's voice request, use tools if needed, and respond concisely in natural spoken language.",
                        False,
                        _collect_status,
                        None,
                        suppress_noise,
                        precomputed_transcript=precomputed_transcript,
                        precomputed_auth=precomputed_auth,
                    )
                )
                live_follow_up_until = assistant._active_until
                turn = voice_res.turn
                if out_meta is not None:
                    out_meta["approval_id"] = brain_inst.engine.pending_approval_id()
                fin_turn = assistant.finalize_voice_turn(turn, speak_reply=False)
                spoken_text_to_play = fin_turn.spoken_text
                should_speak_now, skip_reason = should_speak_turn(
                    turn,
                    speak_replies=bool(speak_flag),
                    reply_mode=str(voice_state.get("voice_reply_mode", "smart")),
                )

                if assistant._turn_requested_stop(turn):
                    live_follow_up_until = 0.0
                    if live_stop_event is not None:
                        live_stop_event.set()
                    voice_state["live_running"] = False
                    voice_state["last_status"] = "Live listening stopped."
                    await ws_hub.broadcast({
                        "type": "voice_status",
                        "message": "Live listening stopped.",
                        "live_running": False,
                    })

                if pending_cancelled_notice and not (spoken_text_to_play or turn.tool_events or turn.approval_request is not None):
                    await ws_hub.broadcast({
                        "type": "voice_status",
                        "message": "Cleared unconfirmed pending approval.",
                        "clear_approval": True,
                    })

                if spoken_text_to_play or turn.tool_events or turn.approval_request is not None:
                    ms = int((time.perf_counter() - t0) * 1000)
                    llm_obj = getattr(brain_inst, "llm", None)
                    route = (
                        "fast_router"
                        if any("[FAST ROUTER]" in s for s in statuses)
                        else str(getattr(llm_obj, "last_route", None) or getattr(llm_obj, "mode", "cloud"))
                    )
                    payload_to_broadcast = {
                        "type": "voice_turn",
                        "turn_id": uuid.uuid4().hex[:12],
                        "heard": turn_heard,
                        "statuses": statuses,
                        "spoken_text": spoken_text_to_play,
                        "tts_played": False,
                        "tts_skipped_reason": None if should_speak_now else skip_reason,
                        "timings": getattr(voice_res, "timings", None) or {},
                        **_serialize_turn(turn, latency_ms=ms, route=route, brain_inst=brain_inst),
                    }
                    await ws_hub.broadcast(payload_to_broadcast)
                elif "[Wake]" in " ".join(statuses):
                    wake_status_to_broadcast = {
                        "type": "voice_status",
                        "message": "Ready — listening...",
                        "clear_approval": pending_cancelled_notice,
                    }

        if payload_to_broadcast is not None:
            played = False
            if (
                speak_flag
                and should_speak_now
                and spoken_text_to_play
                and not (callable(abort_check) and abort_check())
            ):
                played = bool(await anyio.to_thread.run_sync(tts.speak, spoken_text_to_play))
            return {**payload_to_broadcast, "tts_played": played}

        if wake_status_to_broadcast is not None:
            await ws_hub.broadcast(wake_status_to_broadcast)
        return {
            "type": "voice_ignored",
            "heard": "",
            "statuses": statuses,
            "spoken_text": "",
            "tts_played": False,
            "reply": "",
            "tool_rounds": 0,
            "tool_events": [],
            "hit_limit": False,
            "approval_request": None,
        }

    @app.post("/voice/mic", dependencies=[Depends(verifier.verify_http)])
    async def trigger_pc_mic_turn(body: MicTurnBody | None = None):
        cfg = body or MicTurnBody()
        speak_flag = bool(voice_state["speak_replies"] if cfg.speak is None else cfg.speak)

        def _capture() -> bytes | None:
            if cfg.duration_seconds is not None:
                return (mic_recorder or record_microphone_wav)(duration_seconds=cfg.duration_seconds)
            if vad_recorder is not None:
                return vad_recorder()
            return record_vad_utterance_wav(
                silence_seconds=0.45,
                listen_timeout_seconds=12.0,
                is_tts_speaking=lambda: tts.is_speaking,
                on_barge_in=tts.stop,
            )

        try:
            audio_bytes = await anyio.to_thread.run_sync(_capture)
            if not audio_bytes:
                return {"reply": "", "spoken_text": "", "heard": "", "tool_rounds": 0, "tool_events": [], "hit_limit": False, "approval_request": None}
            return await _run_single_voice_bytes(
                audio_bytes,
                speak_flag,
                suppress_noise=False,
                require_wake_word_override=False,  # Explicit 1-Turn Mic button press never needs wake word
            )
        except ValueError as error:
            raise HTTPException(status_code=400, detail=redact_secrets(str(error))) from error
        except Exception as error:
            raise HTTPException(status_code=500, detail=redact_secrets(str(error))) from error

    @app.post("/voice/live/start", dependencies=[Depends(verifier.verify_http)])
    async def start_live_voice():
        nonlocal live_stop_event, live_external_stop_event, live_thread, gemini_live_session
        # Wait briefly outside voice_lock if a previous live worker is still tearing down
        prev_thread = live_thread
        if prev_thread is not None and prev_thread.is_alive() and not voice_state["live_running"]:
            await anyio.to_thread.run_sync(prev_thread.join, 3.0)

        with voice_lock:
            gemini_alive = bool(gemini_live_session is not None and gemini_live_session.is_running)
            whisper_thread_alive = bool(live_thread is not None and live_thread.is_alive())
            if gemini_alive or (whisper_thread_alive and voice_state["live_running"]):
                return await get_voice_status()
            if whisper_thread_alive:
                # Never spawn a second overlapping worker (prevents duplicate turns & native PortAudio/ONNX crashes)
                voice_state["last_status"] = "Previous mic session is still stopping — try again in a second."
                return await get_voice_status()

            loop = asyncio.get_running_loop()
            if voice_state.get("live_engine") == "gemini_live" and runtime_api_key["value"]:
                from intelligence.gemini_live_voice import GeminiLiveVoiceSession

                def _emit_live_ev(ev: dict[str, Any]) -> None:
                    if isinstance(ev.get("live_running"), bool):
                        voice_state["live_running"] = bool(ev["live_running"])
                    if ev.get("message"):
                        voice_state["last_status"] = str(ev["message"])
                    asyncio.run_coroutine_threadsafe(ws_hub.broadcast(ev), loop)

                gemini_live_session = GeminiLiveVoiceSession(
                    _get_brain(),
                    api_key=runtime_api_key["value"],
                    model=str(saved_prefs.get("gemini_live_model") or settings.gemini_live_model),
                    on_event=_emit_live_ev,
                    wake_word_enabled=bool(voice_state["wake_word_enabled"]),
                    enable_screen_stream=True,
                    voice_reply_mode=str(voice_state.get("voice_reply_mode", "smart")),
                )
                voice_state["live_running"] = True
                voice_state["last_status"] = "Gemini Live streaming..."
                gemini_live_session.start()
                return await get_voice_status()

            if voice_state.get("live_engine") == "gemini_live" and not runtime_api_key["value"]:
                voice_state["last_status"] = "No Gemini API key configured — using local Whisper fallback."

            stop_ev = threading.Event()
            ext_stop_ev = threading.Event()
            live_stop_event = stop_ev
            live_external_stop_event = ext_stop_ev
            voice_state["live_running"] = True
            voice_state["last_status"] = "Listening..."
            _get_local_stt()

            def _capture_next(
                interrupt_ev: threading.Event | None = None,
                shared_stream: Any | None = None,
                silence_override: float | None = None,
                on_partial: Callable[[str], None] | None = None,
                partial_transcriber: Callable[[bytes], str | None] | None = None,
            ) -> bytes | None:
                if vad_recorder is not None:
                    return vad_recorder()

                class _CombinedStop:
                    def is_set(self) -> bool:
                        return stop_ev.is_set() or (interrupt_ev is not None and interrupt_ev.is_set())

                return record_vad_utterance_wav(
                    silence_seconds=silence_override if silence_override is not None else 0.45,
                    is_tts_speaking=lambda: tts.is_speaking,
                    stop_event=_CombinedStop(),
                    on_barge_in=tts.stop,
                    existing_stream=shared_stream,
                    on_partial=on_partial,
                    partial_transcriber=partial_transcriber,
                )

            def _emit_ws_sync(payload: dict[str, Any]) -> None:
                try:
                    if not loop.is_closed():
                        asyncio.run_coroutine_threadsafe(ws_hub.broadcast(payload), loop)
                except Exception:
                    pass

            def _interrupt_active_now(reason: str) -> None:
                try:
                    tts.stop()
                except Exception:
                    pass
                _interrupt_live_confirmation()
                if active_brain is not None and hasattr(active_brain, "interrupt"):
                    try:
                        active_brain.interrupt(reason=reason)
                    except Exception:
                        pass
                _emit_ws_sync({
                    "type": "turn_interrupted",
                    "message": reason,
                    "clear_approval": True,
                })

            def _live_worker() -> None:
                shared_mic_ctx = None
                shared_stream = None
                active_turn_box: dict[str, Any] = {
                    "thread": None,
                    "result": None,
                    "meta": {},
                    "error": None,
                    "done": threading.Event(),
                }
                active_turn_box["done"].set()

                def _launch_voice_turn(audio_clip: bytes | None = None, overlay_cmd: str | None = None) -> None:
                    meta: dict[str, Any] = {}
                    active_turn_box["result"] = None
                    active_turn_box["meta"] = meta
                    active_turn_box["error"] = None
                    active_turn_box["done"].clear()

                    def _runner() -> None:
                        try:
                            if overlay_cmd is not None:
                                fut = asyncio.run_coroutine_threadsafe(
                                    _run_overlay_text_command(
                                        overlay_cmd,
                                        bool(voice_state["speak_replies"]),
                                    ),
                                    loop,
                                )
                            else:
                                fut = asyncio.run_coroutine_threadsafe(
                                    _run_single_voice_bytes(
                                        audio_clip or b"",
                                        bool(voice_state["speak_replies"]),
                                        suppress_noise=True,
                                        out_meta=meta,
                                        progress_cb=lambda msg: _emit_ws_sync({"type": "voice_status", "message": msg}),
                                        abort_check=ext_stop_ev.is_set,
                                    ),
                                    loop,
                                )
                            active_turn_box["result"] = fut.result(timeout=90)
                        except Exception as turn_err:
                            active_turn_box["error"] = turn_err
                        finally:
                            active_turn_box["done"].set()

                    t = threading.Thread(target=_runner, daemon=True, name="brady-live-turn")
                    active_turn_box["thread"] = t
                    t.start()

                def _handle_completed_turn_approval(res: dict[str, Any], turn_meta: dict[str, Any]) -> None:
                    expected_approval_id = turn_meta.get("approval_id")
                    # Loop cleanly across chained Tier-2 approvals with retries so a single
                    # noise click or short "yes" clip never wipes approval context.
                    while (
                        res.get("approval_request") is not None
                        and expected_approval_id
                        and not stop_ev.is_set()
                    ):
                        if _get_brain().engine.pending_approval_id() != expected_approval_id:
                            break
                        live_confirm_interrupt.clear()
                        if _get_brain().engine.pending_approval_id() != expected_approval_id:
                            break

                        req = res["approval_request"]
                        req_tool = str(req.get("tool") or "action")
                        expected_act = (
                            str(req.get("args", {}).get("action", "")).lower()
                            if req_tool == "power_action"
                            else None
                        )
                        resolved_by_voice = False
                        next_res: dict[str, Any] | None = None
                        next_approval_id: str | None = None
                        max_confirm_attempts = 4 if vad_recorder is None else 1

                        for attempt_idx in range(max_confirm_attempts):
                            confirm_audio = _capture_next(
                                interrupt_ev=live_confirm_interrupt,
                                shared_stream=shared_stream,
                            )
                            if stop_ev.is_set() or live_confirm_interrupt.is_set():
                                break
                            if _get_brain().engine.pending_approval_id() != expected_approval_id:
                                break
                            if not confirm_audio:
                                if attempt_idx + 1 < max_confirm_attempts:
                                    _emit_ws_sync({
                                        "type": "voice_status",
                                        "message": f"Still waiting for permission ({req_tool}) — say yes/no or click Approve/Deny.",
                                    })
                                continue

                            assistant = _build_assistant()
                            confirm_thresh = assistant._confirmation_threshold(
                                strict_tool=req_tool,
                                expected_action=expected_act,
                            )
                            ok_auth, _, sim_score = assistant._verify_audio_speaker_with_score(
                                confirm_audio,
                                threshold_override=confirm_thresh,
                            )
                            if not ok_auth:
                                if sim_score >= 0.22 and attempt_idx + 1 < max_confirm_attempts:
                                    _emit_ws_sync({
                                        "type": "voice_status",
                                        "message": f"Didn't catch your voice clearly (score={sim_score:.2f}) — say yes/no or click Approve/Deny.",
                                    })
                                continue

                            spoken_choice = assistant.transcribe_audio(confirm_audio, "audio/wav")
                            confirm_intent = classify_local_voice_intent(
                                spoken_choice,
                                wake_word="hey brady",
                                require_wake_word=False,
                            )
                            if confirm_intent.get("action") == "stop_assistant":
                                stop_ev.set()
                                voice_state["live_running"] = False
                                voice_state["last_status"] = "Live listening stopped."
                                async def _cancel_and_stop(target_id: str) -> None:
                                    async with chat_lock:
                                        brain_inst = _get_brain()
                                        if brain_inst.engine.pending_approval_id() == target_id:
                                            brain_inst.cancel_pending_tool(
                                                context_note="Cancelled pending action because voice mode was stopped."
                                            )
                                        await ws_hub.broadcast({
                                            "type": "voice_status",
                                            "message": "Live listening stopped.",
                                            "live_running": False,
                                            "clear_approval": True,
                                        })
                                asyncio.run_coroutine_threadsafe(
                                    _cancel_and_stop(expected_approval_id), loop
                                ).result(timeout=10)
                                if voice_state["speak_replies"] and not ext_stop_ev.is_set():
                                    tts.speak("Stopping voice mode.")
                                break
                            parsed = parse_spoken_approval(
                                spoken_choice,
                                strict_tool=req_tool,
                                expected_action=expected_act,
                            )
                            if parsed is None:
                                if attempt_idx + 1 < max_confirm_attempts:
                                    _emit_ws_sync({
                                        "type": "voice_status",
                                        "message": f"Heard '{spoken_choice or '...'}' — say yes to approve {req_tool} or no to cancel.",
                                    })
                                continue

                            resolved_by_voice = True

                            async def _resolve_from_voice(
                                choice: bool,
                                target_id: str,
                                spoken_heard: str,
                            ) -> tuple[dict[str, Any] | None, str | None]:
                                async with chat_lock:
                                    brain_inst = _get_brain()
                                    if brain_inst.engine.pending_approval_id() != target_id:
                                        return None, None
                                    t = await anyio.to_thread.run_sync(
                                        brain_inst.resolve_pending_tool, choice
                                    )
                                    fin = _build_assistant().finalize_voice_turn(
                                        t, speak_reply=False
                                    )
                                    payload = {
                                        "type": "voice_turn",
                                        "turn_id": uuid.uuid4().hex[:12],
                                        "heard": spoken_heard,
                                        "spoken_text": fin.spoken_text,
                                        "tts_played": False,
                                        **_serialize_turn(t, brain_inst=brain_inst),
                                    }
                                    await ws_hub.broadcast(payload)
                                    return payload, brain_inst.engine.pending_approval_id()

                            next_res, next_approval_id = asyncio.run_coroutine_threadsafe(
                                _resolve_from_voice(parsed, expected_approval_id, spoken_choice.strip()),
                                loop,
                            ).result(timeout=60)
                            if next_res is not None and voice_state["speak_replies"] and next_res.get("spoken_text") and not ext_stop_ev.is_set():
                                tts.speak(next_res["spoken_text"])
                            break

                        if stop_ev.is_set() or live_confirm_interrupt.is_set():
                            break
                        if _get_brain().engine.pending_approval_id() != expected_approval_id:
                            break

                        if resolved_by_voice:
                            if next_res is None:
                                break
                            res = next_res
                            expected_approval_id = next_approval_id
                            continue

                        async def _cancel_unconfirmed(target_id: str, tool_label: str) -> None:
                            async with chat_lock:
                                brain_inst = _get_brain()
                                if brain_inst.engine.pending_approval_id() == target_id:
                                    brain_inst.cancel_pending_tool(
                                        context_note=(
                                            f"I paused to ask permission for '{tool_label}', "
                                            "but didn't receive a clear confirmation in time so I cancelled it. "
                                            "Ask again if you still want me to do it."
                                        )
                                    )
                                    await ws_hub.broadcast({
                                        "type": "voice_status",
                                        "message": f"Action cancelled ({tool_label} timed out without confirmation).",
                                        "clear_approval": True,
                                    })

                        asyncio.run_coroutine_threadsafe(
                            _cancel_unconfirmed(expected_approval_id, req_tool), loop
                        ).result(timeout=10)
                        break

                def _drain_completed_turn() -> None:
                    if not active_turn_box["done"].is_set():
                        return
                    if active_turn_box["thread"] is None:
                        return
                    turn_err = active_turn_box["error"]
                    turn_res = active_turn_box["result"]
                    turn_meta = active_turn_box["meta"]
                    active_turn_box["thread"] = None
                    active_turn_box["result"] = None
                    active_turn_box["error"] = None
                    if turn_err is not None:
                        _emit_ws_sync({"type": "voice_status", "message": f"Voice error: {redact_secrets(str(turn_err))}"})
                        return
                    if isinstance(turn_res, dict) and turn_res.get("approval_request") is not None:
                        _handle_completed_turn_approval(turn_res, turn_meta)

                if vad_recorder is None:
                    try:
                        import sounddevice as sd

                        shared_mic_ctx = sd.RawInputStream(
                            samplerate=16000,
                            channels=1,
                            dtype="int16",
                            blocksize=480,
                        )
                        shared_stream = shared_mic_ctx.__enter__()
                    except Exception:
                        shared_mic_ctx = None
                        shared_stream = None
                from intelligence.speculative_router import SpeculativePreExecutor

                def _spec_launch(app_target: str) -> None:
                    try:
                        b_inst = _get_brain()
                        if hasattr(b_inst, "executor"):
                            b_inst.executor.execute("open_application", {"app_name": app_target}, approved=False)
                    except Exception:
                        pass

                spec_exec = SpeculativePreExecutor(launcher=_spec_launch)
                stt_for_partials = _get_local_stt()
                partial_fn = getattr(stt_for_partials, "transcribe_pcm_partial", None) if stt_for_partials is not None else None

                def _on_live_partial(partial_txt: str) -> None:
                    voice_state["last_heard"] = partial_txt
                    _emit_ws_sync({"type": "voice_partial", "text": partial_txt})
                    if not _is_task_active():
                        hit = spec_exec.on_partial_transcript(partial_txt)
                        if hit:
                            _emit_ws_sync({"type": "voice_status", "message": f"Starting early: opening {hit}…"})

                try:
                    _emit_ws_sync({"type": "voice_status", "message": "Live listening started.", "live_running": True})
                    while not stop_ev.is_set():
                        _drain_completed_turn()
                        spec_exec.reset_turn()

                        # Run queued overlaid commands immediately once current turn finishes
                        if active_turn_box["thread"] is None and not _is_task_active():
                            next_overlay: str | None = None
                            with active_task_lock:
                                if overlay_queue:
                                    next_overlay = overlay_queue.popleft()
                            if next_overlay:
                                _emit_ws_sync({"type": "voice_status", "message": f"Running queued command: {next_overlay}"})
                                _launch_voice_turn(overlay_cmd=next_overlay)
                                if not enable_concurrent_live:
                                    active_turn_box["done"].wait(timeout=95)
                                    _drain_completed_turn()
                                continue

                        busy_now = (active_turn_box["thread"] is not None and not active_turn_box["done"].is_set()) or _is_task_active()
                        try:
                            audio = _capture_next(
                                shared_stream=shared_stream,
                                silence_override=0.42 if busy_now else None,
                                on_partial=_on_live_partial if (callable(partial_fn) and not busy_now) else None,
                                partial_transcriber=partial_fn if (callable(partial_fn) and not busy_now) else None,
                            )
                        except Exception as err:
                            _emit_ws_sync({"type": "voice_status", "message": f"Mic error: {redact_secrets(str(err))}"})
                            time.sleep(0.5)
                            continue
                        if stop_ev.is_set():
                            break
                        _drain_completed_turn()
                        if not audio:
                            continue

                        busy_now = (active_turn_box["thread"] is not None and not active_turn_box["done"].is_set()) or _is_task_active()
                        if enable_concurrent_live and busy_now:
                            # CONCURRENT BARGE-IN & OVERLAY: transcribe WITHOUT waiting on chat_lock!
                            try:
                                assistant = _build_assistant()
                                stt_obj = _get_local_stt()
                                if stt_obj is None:
                                    continue
                                ok_auth, _, sim_score = assistant._verify_audio_speaker_with_score(audio)
                                if not ok_auth and sim_score < 0.22:
                                    continue
                                heard_live = (stt_obj.transcribe_wav(audio) or "").strip()
                                if not heard_live:
                                    continue
                                decision = classify_active_task_voice_command(
                                    heard_live,
                                    wake_word="hey brady",
                                )
                                act = decision.get("action")
                                if act == "ignore":
                                    continue
                                # Allow short spoken stop/cancel interrupts at relaxed confidence (>=0.22),
                                # while keeping strict speaker auth for launching/replacing new commands.
                                if not ok_auth and act not in {"stop_task", "stop_assistant"}:
                                    continue
                                if act == "stop_assistant":
                                    with active_task_lock:
                                        overlay_queue.clear()
                                    _interrupt_active_now("Stopped task and paused voice mode.")
                                    stop_ev.set()
                                    voice_state["live_running"] = False
                                    voice_state["last_status"] = "Live listening stopped."
                                    _emit_ws_sync({
                                        "type": "voice_status",
                                        "message": "Live listening stopped.",
                                        "live_running": False,
                                    })
                                    break
                                if act == "stop_task":
                                    with active_task_lock:
                                        overlay_queue.clear()
                                    _interrupt_active_now(f"Stopped task on voice command ('{heard_live}').")
                                    voice_state["last_status"] = "Stopped. Listening for next command..."
                                    _emit_ws_sync({
                                        "type": "voice_status",
                                        "message": "Stopped. Listening for next command...",
                                    })
                                    continue
                                if act == "overlay_replace":
                                    rep_cmd = str(decision.get("command") or "").strip()
                                    with active_task_lock:
                                        overlay_queue.clear()
                                        if rep_cmd:
                                            overlay_queue.append(rep_cmd)
                                    _interrupt_active_now(f"Stopping and switching to: {rep_cmd}")
                                    _emit_ws_sync({
                                        "type": "voice_status",
                                        "message": f"Stopping and switching to: {rep_cmd}",
                                    })
                                    continue
                                if act == "overlay_append":
                                    extra_cmd = str(decision.get("command") or "").strip()
                                    if extra_cmd:
                                        with active_task_lock:
                                            overlay_queue.append(extra_cmd)
                                        _emit_ws_sync({
                                            "type": "voice_status",
                                            "message": f"Queued extra command: {extra_cmd}",
                                        })
                                    continue
                            except Exception as overlay_err:
                                _emit_ws_sync({"type": "voice_status", "message": f"Overlay voice error: {redact_secrets(str(overlay_err))}"})
                                continue

                        try:
                            _launch_voice_turn(audio_clip=audio)
                            if not enable_concurrent_live:
                                active_turn_box["done"].wait(timeout=95)
                                _drain_completed_turn()
                        except Exception as err:
                            _emit_ws_sync({"type": "voice_status", "message": f"Voice error: {redact_secrets(str(err))}"})
                        time.sleep(0.05)
                finally:
                    t_rem = active_turn_box.get("thread")
                    if t_rem is not None and t_rem.is_alive():
                        t_rem.join(timeout=2.5)
                    if shared_mic_ctx is not None:
                        try:
                            shared_mic_ctx.__exit__(None, None, None)
                        except Exception:
                            pass
                    if live_thread is threading.current_thread():
                        voice_state["live_running"] = False
                        voice_state["last_status"] = "Idle"
                    _emit_ws_sync({"type": "voice_status", "message": "Live listening stopped.", "live_running": False})

            live_thread = threading.Thread(target=_live_worker, daemon=True, name="brady-api-live-voice")
            live_thread.start()

        return await get_voice_status()

    @app.post("/voice/live/stop", dependencies=[Depends(verifier.verify_http)])
    async def stop_live_voice():
        nonlocal gemini_live_session, live_follow_up_until
        live_follow_up_until = 0.0
        with active_task_lock:
            overlay_queue.clear()
        if live_external_stop_event is not None:
            live_external_stop_event.set()
        if live_stop_event is not None:
            live_stop_event.set()
        live_confirm_interrupt.set()
        if gemini_live_session is not None:
            await anyio.to_thread.run_sync(gemini_live_session.stop)
            gemini_live_session = None
        tts.stop()
        voice_state["live_running"] = False
        voice_state["last_status"] = "Stopped"
        await ws_hub.broadcast({
            "type": "voice_status",
            "message": "Live listening stopped.",
            "live_running": False,
        })
        if live_thread is not None and live_thread.is_alive():
            await anyio.to_thread.run_sync(live_thread.join, 4.0)
        return await get_voice_status()

    @app.post("/speaker/enroll", dependencies=[Depends(verifier.verify_http)])
    async def enroll_speaker(request: Request):
        files, fields = await _parse_multipart_form(request)
        upload = files.get("file")
        if upload is None:
            raise HTTPException(status_code=400, detail="Missing audio 'file' upload.")
        label = (fields.get("label") or "owner").strip() or "owner"
        passphrase = fields.get("passphrase")
        try:
            result = await anyio.to_thread.run_sync(
                auth_engine.enroll_owner, [upload["bytes"]], label, passphrase
            )
            return result
        except PermissionError as error:
            raise HTTPException(status_code=403, detail=redact_secrets(str(error))) from error
        except ValueError as error:
            raise HTTPException(status_code=400, detail=redact_secrets(str(error))) from error

    @app.delete("/speaker/enroll", dependencies=[Depends(verifier.verify_http)])
    async def delete_speaker_enrollment(label: str = "owner"):
        clean_label = (label or "owner").strip() or "owner"
        try:
            deleted = await anyio.to_thread.run_sync(auth_engine.delete_profile, clean_label)
            return {"deleted": deleted, "label": clean_label}
        except ValueError as error:
            raise HTTPException(status_code=400, detail=redact_secrets(str(error))) from error

    @app.post("/voice", dependencies=[Depends(verifier.verify_http)])
    async def voice_command(request: Request):
        files, fields = await _parse_multipart_form(request)
        upload = files.get("file")
        if upload is None:
            raise HTTPException(status_code=400, detail="Missing audio 'file' upload.")

        label = (fields.get("label") or "owner").strip() or "owner"
        passphrase = fields.get("passphrase")
        speak_reply = (fields.get("speak") or "false").strip().lower() == "true"

        if settings.speaker_auth_mode == "off":
            auth_similarity = 1.0
            auth_reason = "Speaker verification disabled (BRADY_SPEAKER_AUTH=off)."
        else:
            try:
                auth_res = await anyio.to_thread.run_sync(
                    auth_engine.verify_speaker, upload["bytes"], label, passphrase
                )
            except ValueError as error:
                raise HTTPException(status_code=400, detail=redact_secrets(str(error))) from error

            if not auth_res.verified:
                return {
                    "verified": False,
                    "similarity": round(auth_res.similarity, 4),
                    "reason": auth_res.reason,
                    "reply": auth_res.reply_message,
                    "spoken_text": auth_res.reply_message,
                    "tool_rounds": 0,
                    "tool_events": [],
                    "hit_limit": False,
                    "approval_request": None,
                }
            auth_similarity = round(auth_res.similarity, 4)
            auth_reason = auth_res.reason

        mime_type = upload["content_type"]
        if mime_type == "application/octet-stream" and upload.get("filename"):
            suffix = "." + upload["filename"].rsplit(".", 1)[-1].lower() if "." in upload["filename"] else ""
            mime_type = AUDIO_MIME_TYPES.get(suffix, mime_type)

        async with chat_lock:
            try:
                brain_inst = _get_brain()
                llm_obj = getattr(brain_inst, "llm", None)
                is_local_only = str(getattr(llm_obj, "mode", "hybrid")).strip().lower() == "local"
                # Speaker verification already ran above; avoid double-auth and keep non-local uploads direct
                assistant = VoiceAssistant(
                    brain_inst,
                    speaker=tts,
                    local_stt=_get_local_stt() if is_local_only else None,
                    use_transcript_routing=is_local_only,
                    enable_fast_router=True,
                    local_only=is_local_only,
                    reply_mode=str(voice_state.get("voice_reply_mode", "smart")),
                )
                voice_res = await anyio.to_thread.run_sync(
                    assistant.handle_voice_bytes,
                    upload["bytes"],
                    mime_type,
                    "Listen to the user's voice request, use tools if needed, and respond concisely in natural spoken language.",
                    speak_reply,
                    None,
                    True if is_local_only else False,
                )
                return {
                    "verified": True,
                    "similarity": auth_similarity,
                    "reason": auth_reason,
                    "spoken_text": voice_res.spoken_text,
                    "tts_played": voice_res.tts_played,
                    **_serialize_turn(voice_res.turn, brain_inst=brain_inst),
                }
            except ValueError as error:
                raise HTTPException(status_code=400, detail=redact_secrets(str(error))) from error
            except RuntimeError as error:
                raise HTTPException(status_code=409, detail=redact_secrets(str(error))) from error
            except Exception as error:
                raise HTTPException(status_code=500, detail=redact_secrets(str(error))) from error

    @app.post("/chat/media", dependencies=[Depends(verifier.verify_http)])
    async def chat_media_endpoint(request: Request):
        files, fields = await _parse_multipart_form(request)
        upload = files.get("file")
        if upload is None:
            raise HTTPException(status_code=400, detail="Missing media 'file' upload.")

        message = (fields.get("message") or "Analyze this media and help me.").strip()
        mime_type = upload["content_type"]
        if mime_type == "application/octet-stream" and upload.get("filename"):
            guessed, _ = guess_type(upload["filename"])
            if guessed:
                mime_type = guessed

        async with chat_lock:
            try:
                turn = await anyio.to_thread.run_sync(
                    _get_brain().chat_with_media,
                    message,
                    upload["bytes"],
                    mime_type,
                )
                return _serialize_turn(turn)
            except ValueError as error:
                raise HTTPException(status_code=400, detail=redact_secrets(str(error))) from error
            except RuntimeError as error:
                raise HTTPException(status_code=409, detail=redact_secrets(str(error))) from error
            except Exception as error:
                raise HTTPException(status_code=500, detail=redact_secrets(str(error))) from error

    @app.websocket("/ws/chat")
    async def websocket_chat(websocket: WebSocket):
        if not verifier.verify_websocket(websocket):
            await websocket.close(code=4401)
            return

        await websocket.accept()
        ws_hub.add(websocket)
        try:
            while True:
                try:
                    data = await websocket.receive_json()
                except WebSocketDisconnect:
                    raise
                except (ValueError, TypeError):
                    await websocket.send_json({"type": "error", "detail": "Invalid JSON message."})
                    continue

                if not isinstance(data, dict):
                    await websocket.send_json({"type": "error", "detail": "Expected a JSON object."})
                    continue

                msg_type = data.get("type")

                if msg_type == "ping":
                    await websocket.send_json({"type": "pong"})
                elif msg_type == "chat":
                    message = data.get("message", "")
                    sess_key = str(data.get("session_id") or "default").strip() or "default"
                    speak_stream = bool(data.get("speak", False))
                    turn_id = uuid.uuid4().hex[:12]
                    async with _get_session_lock(sess_key):
                        try:
                            brain_inst = _get_brain()
                            t0 = time.perf_counter()
                            loop = asyncio.get_running_loop()
                            sent_acc = SentenceAccumulator(min_chars=24)
                            delta_q: asyncio.Queue[str | None] = asyncio.Queue()
                            tts_q: asyncio.Queue[str | None] = asyncio.Queue()

                            async def _drain_deltas() -> None:
                                while True:
                                    chunk = await delta_q.get()
                                    if chunk is None:
                                        break
                                    await websocket.send_json({
                                        "type": "turn_delta",
                                        "turn_id": turn_id,
                                        "delta": chunk,
                                    })

                            async def _drain_tts() -> None:
                                while True:
                                    sent = await tts_q.get()
                                    if sent is None:
                                        break
                                    await anyio.to_thread.run_sync(tts.speak, sent)

                            delta_task = asyncio.create_task(_drain_deltas())
                            tts_task = asyncio.create_task(_drain_tts()) if speak_stream else None

                            def _on_delta(chunk: str) -> None:
                                if not chunk:
                                    return
                                loop.call_soon_threadsafe(delta_q.put_nowait, chunk)
                                if speak_stream:
                                    for sentence in sent_acc.push(chunk):
                                        loop.call_soon_threadsafe(tts_q.put_nowait, sentence)

                            try:
                                turn = await anyio.to_thread.run_sync(
                                    lambda: brain_inst.chat(message, on_delta=_on_delta)
                                )
                            finally:
                                loop.call_soon_threadsafe(delta_q.put_nowait, None)
                                await delta_task
                                if tts_task is not None:
                                    tail = sent_acc.flush()
                                    if tail:
                                        loop.call_soon_threadsafe(tts_q.put_nowait, tail)
                                    loop.call_soon_threadsafe(tts_q.put_nowait, None)
                                    await tts_task
                            ms = int((time.perf_counter() - t0) * 1000)
                            llm_obj = getattr(brain_inst, "llm", None)
                            route = str(getattr(llm_obj, "last_route", None) or getattr(llm_obj, "mode", "cloud"))
                            await websocket.send_json({
                                "type": "turn",
                                "turn_id": turn_id,
                                **_serialize_turn(turn, latency_ms=ms, route=route, brain_inst=brain_inst),
                            })
                        except Exception as error:
                            await websocket.send_json({
                                "type": "error",
                                "detail": redact_secrets(str(error)),
                            })
                elif msg_type == "approve_tool":
                    raw_approved = data.get("approved")
                    if not isinstance(raw_approved, bool):
                        await websocket.send_json({
                            "type": "error",
                            "detail": "'approved' must be a boolean (true or false).",
                        })
                        continue
                    _interrupt_live_confirmation()
                    async with chat_lock:
                        try:
                            brain_inst = _get_brain()
                            req_aid = data.get("approval_id")
                            if req_aid and brain_inst.engine.pending_approval_id() != req_aid:
                                await websocket.send_json({
                                    "type": "error",
                                    "detail": "That approval card is outdated — refresh to see the current pending action.",
                                })
                                continue
                            turn = await anyio.to_thread.run_sync(
                                brain_inst.resolve_pending_tool, raw_approved
                            )
                            await websocket.send_json({
                                "type": "turn",
                                **_serialize_turn(turn, brain_inst=brain_inst),
                            })
                            await ws_hub.broadcast(
                                {
                                    "type": "approval_sync",
                                    "pending_approval": _pending_approval_dict(brain_inst),
                                },
                                exclude=websocket,
                            )
                        except Exception as error:
                            await websocket.send_json({
                                "type": "error",
                                "detail": redact_secrets(str(error)),
                            })
                else:
                    await websocket.send_json({"type": "error", "detail": "Unknown message type."})
        except WebSocketDisconnect:
            pass
        finally:
            ws_hub.remove(websocket)

    return app


if __name__ == "__main__":
    import uvicorn

    redactor = _TokenRedactingLogFilter()
    logging.getLogger("uvicorn.access").addFilter(redactor)
    logging.getLogger("uvicorn.error").addFilter(redactor)
    uvicorn.run(
        create_app(speaker_auth=SpeakerAuthenticator.create_advanced(threshold=settings.speaker_threshold)),
        host=settings.api_host,
        port=settings.api_port,
    )
