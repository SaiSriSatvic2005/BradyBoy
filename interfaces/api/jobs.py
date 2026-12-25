import asyncio
from typing import Any, Callable
import anyio
from fastapi import WebSocket

from core.safety import redact_secrets
from memory.repositories import BackgroundJobRepository


class WebSocketHub:
    """Tracks connected WebSocket clients and broadcasts async notifications with per-socket timeout."""

    def __init__(self, send_timeout_seconds: float = 2.0):
        self._connections: set[WebSocket] = set()
        self._send_timeout = max(0.5, float(send_timeout_seconds))

    def add(self, ws: WebSocket) -> None:
        self._connections.add(ws)

    def remove(self, ws: WebSocket) -> None:
        self._connections.discard(ws)

    async def broadcast(self, payload: dict[str, Any], exclude: WebSocket | None = None) -> None:
        targets = [ws for ws in list(self._connections) if exclude is None or ws is not exclude]
        if not targets:
            return

        async def _send_one(ws: WebSocket) -> WebSocket | None:
            try:
                await asyncio.wait_for(ws.send_json(payload), timeout=self._send_timeout)
                return None
            except Exception:
                return ws

        results = await asyncio.gather(*(_send_one(ws) for ws in targets), return_exceptions=True)
        for ws, outcome in zip(targets, results):
            if outcome is ws or isinstance(outcome, Exception):
                self._connections.discard(ws)


class BackgroundJobManager:
    """Runs long-running Brady tasks with bounded concurrency, timeout, and startup crash recovery."""

    def __init__(
        self,
        brain_factory: Callable[[], Any],
        ws_hub: WebSocketHub | None = None,
        max_workers: int = 2,
        job_timeout_seconds: float = 180.0,
    ):
        self.brain_factory = brain_factory
        self.ws_hub = ws_hub or WebSocketHub()
        self._semaphore = asyncio.Semaphore(max(1, int(max_workers)))
        self.job_timeout_seconds = max(10.0, float(job_timeout_seconds))
        self._tasks: set[asyncio.Task] = set()

    @staticmethod
    def recover_stale_jobs() -> int:
        try:
            return BackgroundJobRepository.recover_interrupted_jobs()
        except Exception:
            return 0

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
        async with self._semaphore:
            BackgroundJobRepository.mark_running(job_id)
            try:
                reply_text = await asyncio.wait_for(
                    anyio.to_thread.run_sync(self._run_sync_job, prompt),
                    timeout=self.job_timeout_seconds,
                )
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
            except asyncio.TimeoutError:
                err_msg = f"Background job timed out after {int(self.job_timeout_seconds)}s."
                BackgroundJobRepository.mark_failed(job_id, err_msg)
                await self.ws_hub.broadcast({
                    "type": "job_failed",
                    "job_id": job_id,
                    "status": "failed",
                    "error": err_msg,
                    "job": {
                        "id": job_id,
                        "status": "failed",
                        "error_text": err_msg,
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
