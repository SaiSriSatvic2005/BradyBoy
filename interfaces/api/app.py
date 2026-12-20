import asyncio
from contextlib import asynccontextmanager
from dataclasses import asdict
from datetime import datetime, timezone
from email.parser import BytesParser
from email.policy import default as email_default_policy
import logging
import json
from mimetypes import guess_type
import os
import re
import socket
import threading
import time
from typing import Any, Callable
import uuid
import warnings
import anyio
from fastapi import Depends, FastAPI, HTTPException, Query, Request, WebSocket, WebSocketDisconnect, status
from pydantic import BaseModel, Field, StrictBool

from agent.brain import BradyBrain
from config.runtime_prefs import load_runtime_prefs, save_runtime_prefs
from config.settings import DATA_ROOT, ENV_FILE, IS_PACKAGED, save_env_values, settings
from core.agent import AgentTurnResult
from core.safety import redact_secrets
from intelligence.speaker_auth import (
    SpeakerAuthenticator,
    ensure_neural_speaker_model,
    extract_neural_wav_voiceprint,
    is_neural_speaker_model_ready,
)
from intelligence.tts import POPULAR_EDGE_VOICES, TTSEngine, warmup_piper_voice
from intelligence.voice import (
    AUDIO_MIME_TYPES,
    LocalWhisperSTT,
    VoiceAssistant,
    classify_local_voice_intent,
    parse_spoken_approval,
    record_microphone_wav,
    record_vad_utterance_wav,
)
from interfaces.api.auth import TokenVerifier
from interfaces.api.jobs import BackgroundJobManager, WebSocketHub
from memory.database import get_connection
from memory.memory_manager import delete_memory, retrieve_memory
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


class JobRequestBody(BaseModel):
    prompt: str = Field(..., min_length=1)


class PreferenceResolveBody(BaseModel):
    confirmation: str = Field(..., min_length=1)


class VoiceSettingsBody(BaseModel):
    speak_replies: StrictBool | None = None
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


def _discover_lan_urls(port: int) -> list[str]:
    """Return permanent Tailscale URLs first, followed by LAN/hotspot IPv4 URLs for Android setup."""
    import ipaddress
    import shutil
    import subprocess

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
    return out


class _TokenRedactingLogFilter(logging.Filter):
    _TOKEN_QS_RE = re.compile(r"(token=)[^&\s\"']+", re.IGNORECASE)

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            if isinstance(record.msg, str) and "token=" in record.msg:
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


def _serialize_turn(
    turn: AgentTurnResult,
    latency_ms: int | None = None,
    route: str | None = None,
) -> dict[str, Any]:
    out = {
        "reply": turn.reply,
        "tool_rounds": turn.tool_rounds,
        "tool_events": turn.tool_events,
        "hit_limit": turn.hit_limit,
        "approval_request": asdict(turn.approval_request) if turn.approval_request else None,
    }
    if latency_ms is not None:
        out["latency_ms"] = int(latency_ms)
    if route is not None:
        out["route"] = route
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
    voice_state: dict[str, Any] = {
        "speak_replies": bool(saved_prefs.get("speak_replies", True)),
        "wake_word_enabled": bool(saved_prefs.get("wake_word_enabled", True)),
        "live_engine": str(saved_prefs.get("live_engine", "whisper")).strip().lower() or "whisper",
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

    def _interrupt_live_confirmation() -> None:
        live_confirm_interrupt.set()
        try:
            tts.stop()
        except Exception:
            pass

    def _pending_approval_dict(brain_inst: BradyBrain | None = None) -> dict[str, Any] | None:
        target = brain_inst or _get_brain()
        info = target.engine.pending_approval_info()
        return asdict(info) if info is not None else None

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
        )

    def _default_brain() -> BradyBrain:
        return brain if brain is not None else BradyBrain()

    active_brain: BradyBrain | None = brain
    prefs_applied = False
    chat_lock = asyncio.Lock()
    runtime_api_key = {"value": (settings.gemini_api_key or "").strip()}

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
        return active_brain

    def _worker_factory() -> BradyBrain:
        if job_brain_factory is not None:
            return job_brain_factory()
        worker_brain = BradyBrain()
        if runtime_api_key["value"]:
            _apply_api_key_to_brain(worker_brain, runtime_api_key["value"])
        return worker_brain

    job_manager = BackgroundJobManager(_worker_factory, ws_hub=ws_hub)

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
                        await ws_hub.broadcast({
                            "type": "reminder_due",
                            "reminder": rem,
                        })
            except asyncio.CancelledError:
                raise
            except Exception as error:
                warnings.warn(f"Reminder poller error: {error}", RuntimeWarning)
            await asyncio.sleep(reminder_poll_seconds)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        for log_name in ("uvicorn.access", "uvicorn.error"):
            target_log = logging.getLogger(log_name)
            if not any(isinstance(f, _TokenRedactingLogFilter) for f in target_log.filters):
                target_log.addFilter(_TokenRedactingLogFilter())
        _get_brain()
        if enable_reminder_loop and getattr(tts, "provider", "edge") in {"piper", "fast"} and tts_engine is None:
            threading.Thread(target=warmup_piper_voice, daemon=True, name="brady-piper-warmup").start()
        if enable_reminder_loop:
            _get_local_stt()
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

    @app.get("/setup/status", dependencies=[Depends(verifier.verify_http)])
    async def get_setup_status():
        return {
            "gemini_api_key_configured": bool(runtime_api_key["value"]),
            "is_packaged": bool(IS_PACKAGED),
            "data_dir": str(DATA_ROOT),
            "env_path": str(ENV_FILE),
            "api_port": settings.api_port,
        }

    @app.post("/setup/config", dependencies=[Depends(verifier.verify_http)])
    async def save_setup_config(body: SetupConfigBody):
        clean_key = (body.gemini_api_key or "").replace("\r", "").replace("\n", "").strip()
        if clean_key and len(clean_key) < 10:
            raise HTTPException(status_code=400, detail="API key looks too short. Paste your full Gemini API key.")
        try:
            save_env_values({"GEMINI_API_KEY": clean_key}, env_path=ENV_FILE)
        except Exception as error:
            raise HTTPException(status_code=500, detail=redact_secrets(str(error))) from error
        os.environ["GEMINI_API_KEY"] = clean_key
        runtime_api_key["value"] = clean_key
        if active_brain is not None:
            _apply_api_key_to_brain(active_brain, clean_key)
        return {
            "saved": True,
            "gemini_api_key_configured": bool(clean_key),
            "env_path": str(ENV_FILE),
        }

    @app.get("/briefing", dependencies=[Depends(verifier.verify_http)])
    async def get_briefing():
        text = await anyio.to_thread.run_sync(_get_brain().get_startup_briefing)
        return {"briefing": text}

    @app.post("/chat", dependencies=[Depends(verifier.verify_http)])
    async def chat_endpoint(body: ChatRequest):
        async with chat_lock:
            try:
                t0 = time.perf_counter()
                brain_inst = _get_brain()
                turn = await anyio.to_thread.run_sync(brain_inst.chat, body.message)
                ms = int((time.perf_counter() - t0) * 1000)
                llm = getattr(brain_inst, "llm", None)
                route = str(getattr(llm, "last_route", None) or getattr(llm, "mode", "cloud"))
                return _serialize_turn(turn, latency_ms=ms, route=route)
            except ValueError as error:
                raise HTTPException(status_code=400, detail=redact_secrets(str(error))) from error
            except RuntimeError as error:
                raise HTTPException(status_code=409, detail=redact_secrets(str(error))) from error
            except Exception as error:
                raise HTTPException(status_code=500, detail=redact_secrets(str(error))) from error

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
                turn = await anyio.to_thread.run_sync(
                    brain_inst.resolve_pending_tool, body.approved
                )
                await ws_hub.broadcast({
                    "type": "approval_sync",
                    "pending_approval": _pending_approval_dict(brain_inst),
                })
                return _serialize_turn(turn)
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
        rows = await anyio.to_thread.run_sync(retrieve_memory, category, keyword)
        return {"memories": [dict(r) for r in rows]}

    @app.delete("/memories/{memory_id}", dependencies=[Depends(verifier.verify_http)])
    async def remove_memory(memory_id: int):
        res = await anyio.to_thread.run_sync(delete_memory, memory_id)
        if not res.get("success"):
            raise HTTPException(status_code=404, detail=res.get("message", "Not found"))
        return res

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
        return {"reminders": items}

    @app.post("/reminders/{reminder_id}/cancel", dependencies=[Depends(verifier.verify_http)])
    async def cancel_reminder(reminder_id: int):
        ok = await anyio.to_thread.run_sync(ReminderRepository.cancel_reminder, reminder_id)
        if not ok:
            raise HTTPException(status_code=404, detail="Pending reminder not found.")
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
            "wake_word_enabled": bool(voice_state["wake_word_enabled"]),
            "tts_voice": tts.preset_name if tts.preset_name != "custom" else tts.voice,
            "tts_provider": tts_prov,
            "fast_tts": tts_prov in {"fast", "sapi", "piper"},
            "stt_model": stt_cur,
            "stt_models": ["tiny.en", "base.en", "small.en"],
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

        if body.brain_mode is not None and body.brain_mode.strip():
            clean_mode = body.brain_mode.strip().lower()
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
        nonlocal live_follow_up_until
        statuses: list[str] = []
        turn_heard = ""
        pending_cancelled_notice = False
        payload_to_broadcast: dict[str, Any] | None = None
        spoken_text_to_play = ""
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
                    try:
                        maybe_choice_text = await anyio.to_thread.run_sync(
                            assistant.transcribe_audio, audio_bytes, "audio/wav"
                        )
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
                        payload_to_broadcast = {
                            "type": "voice_turn",
                            "turn_id": uuid.uuid4().hex[:12],
                            "heard": turn_heard,
                            "statuses": statuses,
                            "spoken_text": spoken_text_to_play,
                            "tts_played": False,
                            **_serialize_turn(resolved_turn),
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
                    )
                )
                live_follow_up_until = assistant._active_until
                turn = voice_res.turn
                if out_meta is not None:
                    out_meta["approval_id"] = brain_inst.engine.pending_approval_id()
                fin_turn = assistant.finalize_voice_turn(turn, speak_reply=False)
                spoken_text_to_play = fin_turn.spoken_text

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
                        "timings": getattr(voice_res, "timings", None) or {},
                        **_serialize_turn(turn, latency_ms=ms, route=route),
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
            if speak_flag and spoken_text_to_play and not (callable(abort_check) and abort_check()):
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
                silence_seconds=0.75,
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
            if voice_state.get("live_engine") == "gemini_live":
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
                )
                voice_state["live_running"] = True
                voice_state["last_status"] = "Gemini Live streaming..."
                gemini_live_session.start()
                return await get_voice_status()

            stop_ev = threading.Event()
            ext_stop_ev = threading.Event()
            live_stop_event = stop_ev
            live_external_stop_event = ext_stop_ev
            voice_state["live_running"] = True
            voice_state["last_status"] = "Listening..."
            _get_local_stt()

            def _capture_next(interrupt_ev: threading.Event | None = None, shared_stream: Any | None = None) -> bytes | None:
                if vad_recorder is not None:
                    return vad_recorder()

                class _CombinedStop:
                    def is_set(self) -> bool:
                        return stop_ev.is_set() or (interrupt_ev is not None and interrupt_ev.is_set())

                return record_vad_utterance_wav(
                    silence_seconds=0.75,
                    is_tts_speaking=lambda: tts.is_speaking,
                    stop_event=_CombinedStop(),
                    on_barge_in=tts.stop,
                    existing_stream=shared_stream,
                )

            def _live_worker() -> None:
                shared_mic_ctx = None
                shared_stream = None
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
                try:
                    asyncio.run_coroutine_threadsafe(
                        ws_hub.broadcast({"type": "voice_status", "message": "Live listening started.", "live_running": True}),
                        loop,
                    )
                    while not stop_ev.is_set():
                        try:
                            audio = _capture_next(shared_stream=shared_stream)
                        except Exception as err:
                            asyncio.run_coroutine_threadsafe(
                                ws_hub.broadcast({"type": "voice_status", "message": f"Mic error: {redact_secrets(str(err))}"}),
                                loop,
                            )
                            time.sleep(0.5)
                            continue
                        if stop_ev.is_set() or not audio:
                            continue
                        try:
                            turn_meta: dict[str, Any] = {}

                            def _emit_progress(msg: str) -> None:
                                asyncio.run_coroutine_threadsafe(
                                    ws_hub.broadcast({"type": "voice_status", "message": msg}),
                                    loop,
                                )

                            fut = asyncio.run_coroutine_threadsafe(
                                _run_single_voice_bytes(
                                    audio,
                                    bool(voice_state["speak_replies"]),
                                    suppress_noise=True,
                                    out_meta=turn_meta,
                                    progress_cb=_emit_progress,
                                    abort_check=ext_stop_ev.is_set,
                                ),
                                loop,
                            )
                            res = fut.result(timeout=90)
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
                                            asyncio.run_coroutine_threadsafe(
                                                ws_hub.broadcast({
                                                    "type": "voice_status",
                                                    "message": f"Still waiting for permission ({req_tool}) — say yes/no or click Approve/Deny.",
                                                }),
                                                loop,
                                            )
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
                                            asyncio.run_coroutine_threadsafe(
                                                ws_hub.broadcast({
                                                    "type": "voice_status",
                                                    "message": f"Didn't catch your voice clearly (score={sim_score:.2f}) — say yes/no or click Approve/Deny.",
                                                }),
                                                loop,
                                            )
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
                                            asyncio.run_coroutine_threadsafe(
                                                ws_hub.broadcast({
                                                    "type": "voice_status",
                                                    "message": f"Heard '{spoken_choice or '...'}' — say yes to approve {req_tool} or no to cancel.",
                                                }),
                                                loop,
                                            )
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
                                                **_serialize_turn(t),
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
                        except Exception as err:
                            asyncio.run_coroutine_threadsafe(
                                ws_hub.broadcast({"type": "voice_status", "message": f"Voice error: {redact_secrets(str(err))}"}),
                                loop,
                            )
                        time.sleep(0.08)
                finally:
                    if shared_mic_ctx is not None:
                        try:
                            shared_mic_ctx.__exit__(None, None, None)
                        except Exception:
                            pass
                    if live_thread is threading.current_thread():
                        voice_state["live_running"] = False
                        voice_state["last_status"] = "Idle"
                    try:
                        if not loop.is_closed():
                            asyncio.run_coroutine_threadsafe(
                                ws_hub.broadcast({"type": "voice_status", "message": "Live listening stopped.", "live_running": False}),
                                loop,
                            )
                    except Exception:
                        pass

            live_thread = threading.Thread(target=_live_worker, daemon=True, name="brady-api-live-voice")
            live_thread.start()

        return await get_voice_status()

    @app.post("/voice/live/stop", dependencies=[Depends(verifier.verify_http)])
    async def stop_live_voice():
        nonlocal gemini_live_session, live_follow_up_until
        live_follow_up_until = 0.0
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
                    local_stt=_get_local_stt() if is_local_only else stt_instance,
                    use_transcript_routing=is_local_only,
                    enable_fast_router=True,
                    local_only=is_local_only,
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
                    **_serialize_turn(voice_res.turn),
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
                    async with chat_lock:
                        try:
                            turn = await anyio.to_thread.run_sync(_get_brain().chat, message)
                            await websocket.send_json({
                                "type": "turn",
                                **_serialize_turn(turn),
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
                            turn = await anyio.to_thread.run_sync(
                                brain_inst.resolve_pending_tool, raw_approved
                            )
                            await websocket.send_json({
                                "type": "turn",
                                **_serialize_turn(turn),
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
