import asyncio
from contextlib import asynccontextmanager
from dataclasses import asdict
from datetime import datetime, timezone
from typing import Any, Callable
import anyio
from fastapi import Depends, FastAPI, HTTPException, WebSocket, WebSocketDisconnect, status
from pydantic import BaseModel, Field

from agent.brain import BradyBrain
from core.agent import AgentTurnResult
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
    approved: bool


class JobRequestBody(BaseModel):
    prompt: str = Field(..., min_length=1)


class PreferenceResolveBody(BaseModel):
    confirmation: str = Field(..., min_length=1)


def _serialize_turn(turn: AgentTurnResult) -> dict[str, Any]:
    return {
        "reply": turn.reply,
        "tool_rounds": turn.tool_rounds,
        "tool_events": turn.tool_events,
        "hit_limit": turn.hit_limit,
        "approval_request": asdict(turn.approval_request) if turn.approval_request else None,
    }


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


def create_app(
    brain: BradyBrain | None = None,
    job_brain_factory: Callable[[], BradyBrain] | None = None,
    api_token: str | None = None,
    enable_reminder_loop: bool = True,
    reminder_poll_seconds: float = 15.0,
) -> FastAPI:
    """Create the Always-On FastAPI Brady server with auth, async jobs, and WebSockets."""
    verifier = TokenVerifier(api_token)
    ws_hub = WebSocketHub()

    def _default_brain() -> BradyBrain:
        return brain if brain is not None else BradyBrain()

    active_brain: BradyBrain | None = brain
    chat_lock = asyncio.Lock()

    def _get_brain() -> BradyBrain:
        nonlocal active_brain
        if active_brain is None:
            active_brain = _default_brain()
        return active_brain

    def _worker_factory() -> BradyBrain:
        if job_brain_factory is not None:
            return job_brain_factory()
        return BradyBrain()

    job_manager = BackgroundJobManager(_worker_factory, ws_hub=ws_hub)

    async def _reminder_poller():
        while True:
            try:
                now_iso = datetime.now(timezone.utc).isoformat()
                due = await anyio.to_thread.run_sync(ReminderRepository.get_due_reminders, now_iso)
                for rem in due:
                    await anyio.to_thread.run_sync(ReminderRepository.mark_triggered, rem["id"])
                    await ws_hub.broadcast({
                        "type": "reminder_due",
                        "reminder": rem,
                    })
            except asyncio.CancelledError:
                raise
            except Exception:
                pass
            await asyncio.sleep(reminder_poll_seconds)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        _get_brain()
        poller_task = (
            asyncio.create_task(_reminder_poller()) if enable_reminder_loop else None
        )
        try:
            yield
        finally:
            if poller_task is not None:
                poller_task.cancel()
                try:
                    await poller_task
                except asyncio.CancelledError:
                    pass
            await job_manager.wait_all()
            try:
                await anyio.to_thread.run_sync(_get_brain().end_session, False)
            except Exception:
                pass

    app = FastAPI(title="Brady Personal AI Core", version="1.0.0", lifespan=lifespan)

    @app.get("/health")
    async def health():
        return {"status": "ok", "version": "1.0.0"}

    @app.get("/briefing", dependencies=[Depends(verifier.verify_http)])
    async def get_briefing():
        text = await anyio.to_thread.run_sync(_get_brain().get_startup_briefing)
        return {"briefing": text}

    @app.post("/chat", dependencies=[Depends(verifier.verify_http)])
    async def chat_endpoint(body: ChatRequest):
        async with chat_lock:
            try:
                turn = await anyio.to_thread.run_sync(_get_brain().chat, body.message)
                return _serialize_turn(turn)
            except ValueError as error:
                raise HTTPException(status_code=400, detail=str(error)) from error
            except RuntimeError as error:
                raise HTTPException(status_code=409, detail=str(error)) from error

    @app.post("/approvals/tool", dependencies=[Depends(verifier.verify_http)])
    async def resolve_tool_approval(body: ApprovalRequestBody):
        async with chat_lock:
            try:
                turn = await anyio.to_thread.run_sync(
                    _get_brain().resolve_pending_tool, body.approved
                )
                return _serialize_turn(turn)
            except RuntimeError as error:
                raise HTTPException(status_code=409, detail=str(error)) from error

    @app.post("/jobs", status_code=status.HTTP_202_ACCEPTED, dependencies=[Depends(verifier.verify_http)])
    async def create_background_job(body: JobRequestBody):
        try:
            return job_manager.enqueue(body.prompt)
        except ValueError as error:
            raise HTTPException(status_code=400, detail=str(error)) from error

    @app.get("/jobs", dependencies=[Depends(verifier.verify_http)])
    async def list_jobs(limit: int = 20):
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
        res = await anyio.to_thread.run_sync(
            resolve_pending_preference, pending_id, body.confirmation
        )
        return res

    @app.get("/projects", dependencies=[Depends(verifier.verify_http)])
    async def list_projects(status_filter: str = "active"):
        items = await anyio.to_thread.run_sync(ProjectRepository.list_projects, status_filter)
        return {"projects": items}

    @app.get("/tasks", dependencies=[Depends(verifier.verify_http)])
    async def list_tasks(status_filter: str | None = "pending"):
        items = await anyio.to_thread.run_sync(TaskRepository.list_tasks, status_filter)
        return {"tasks": items}

    @app.get("/reminders", dependencies=[Depends(verifier.verify_http)])
    async def list_reminders():
        items = await anyio.to_thread.run_sync(ReminderRepository.list_pending_reminders)
        return {"reminders": items}

    @app.get("/audit", dependencies=[Depends(verifier.verify_http)])
    async def list_audit(limit: int = 30):
        items = await anyio.to_thread.run_sync(_fetch_audit_logs, limit)
        return {"audit_logs": items}

    @app.websocket("/ws/chat")
    async def websocket_chat(websocket: WebSocket):
        if not verifier.verify_websocket(websocket):
            await websocket.close(code=4401)
            return

        await websocket.accept()
        ws_hub.add(websocket)
        try:
            while True:
                data = await websocket.receive_json()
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
                            await websocket.send_json({"type": "error", "detail": str(error)})
                elif msg_type == "approve_tool":
                    approved = bool(data.get("approved", False))
                    async with chat_lock:
                        try:
                            turn = await anyio.to_thread.run_sync(
                                _get_brain().resolve_pending_tool, approved
                            )
                            await websocket.send_json({
                                "type": "turn",
                                **_serialize_turn(turn),
                            })
                        except Exception as error:
                            await websocket.send_json({"type": "error", "detail": str(error)})
                else:
                    await websocket.send_json({"type": "error", "detail": "Unknown message type."})
        except WebSocketDisconnect:
            pass
        finally:
            ws_hub.remove(websocket)

    return app
