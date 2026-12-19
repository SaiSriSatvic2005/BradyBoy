import asyncio
from typing import Any, Callable
import anyio
from fastapi import WebSocket

from core.safety import redact_secrets
from memory.repositories import BackgroundJobRepository


class WebSocketHub:
    """Tracks connected WebSocket clients and broadcasts async notifications."""

    def __init__(self):
        self._connections: set[WebSocket] = set()

    def add(self, ws: WebSocket) -> None:
        self._connections.add(ws)

    def remove(self, ws: WebSocket) -> None:
        self._connections.discard(ws)

    async def broadcast(self, payload: dict[str, Any], exclude: WebSocket | None = None) -> None:
        stale: list[WebSocket] = []
        for ws in list(self._connections):
            if exclude is not None and ws is exclude:
                continue
            try:
                await ws.send_json(payload)
            except Exception:
                stale.append(ws)
        for ws in stale:
            self._connections.discard(ws)


class BackgroundJobManager:
    """Runs long-running Brady tasks in background worker threads without blocking chat."""

    def __init__(
        self,
        brain_factory: Callable[[], Any],
        ws_hub: WebSocketHub | None = None,
    ):
        self.brain_factory = brain_factory
        self.ws_hub = ws_hub or WebSocketHub()
        self._tasks: set[asyncio.Task] = set()

    def enqueue(self, prompt: str) -> dict[str, Any]:
        if not isinstance(prompt, str) or not prompt.strip():
            raise ValueError("Job prompt cannot be empty.")
        clean_prompt = prompt.strip()
        job_id = BackgroundJobRepository.create_job(clean_prompt)
        task = asyncio.create_task(self._execute_job(job_id, clean_prompt))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return {"id": job_id, "job_id": job_id, "status": "queued", "prompt": clean_prompt}

    def _run_sync_job(self, prompt: str) -> str:
        worker_brain = self.brain_factory()
        turn = worker_brain.chat(prompt)
        if turn.approval_request is not None:
            worker_brain.cancel_pending_tool()
            return (
                f"Background job paused: approval required for tool "
                f"'{turn.approval_request.tool}' ({turn.approval_request.reason})."
            )
        worker_brain.end_session(use_llm=False)
        return turn.reply

    async def _execute_job(self, job_id: int, prompt: str) -> None:
        BackgroundJobRepository.mark_running(job_id)
        try:
            reply_text = await anyio.to_thread.run_sync(self._run_sync_job, prompt)
            safe_reply = redact_secrets(reply_text)
            BackgroundJobRepository.mark_completed(job_id, safe_reply)
            await self.ws_hub.broadcast({
                "type": "job_completed",
                "job_id": job_id,
                "status": "completed",
                "result": safe_reply,
                "job": {
                    "id": job_id,
                    "status": "completed",
                    "result_text": safe_reply,
                },
            })
        except Exception as error:
            safe_err = redact_secrets(str(error))
            BackgroundJobRepository.mark_failed(job_id, safe_err)
            await self.ws_hub.broadcast({
                "type": "job_failed",
                "job_id": job_id,
                "status": "failed",
                "error": safe_err,
                "job": {
                    "id": job_id,
                    "status": "failed",
                    "error_text": safe_err,
                },
            })

    async def wait_all(self) -> None:
        if self._tasks:
            await asyncio.gather(*list(self._tasks), return_exceptions=True)
