import os
import secrets
import threading
import time
from fastapi import Header, HTTPException, WebSocket, status

from config.settings import settings


def _clean_secret_token(raw: str | None) -> str:
    if not isinstance(raw, str):
        return ""
    val = raw.replace("\ufeff", "").replace("\u200b", "").strip()
    if len(val) >= 2 and ((val[0] == '"' and val[-1] == '"') or (val[0] == "'" and val[-1] == "'")):
        val = val[1:-1].strip()
    return val


class TokenVerifier:
    """Fail-closed Bearer token verifier for REST and WebSocket endpoints."""

    def __init__(self, expected_token: str | None = None):
        raw = expected_token if expected_token is not None else (os.getenv("BRADY_API_TOKEN") or settings.api_token)
        cleaned = _clean_secret_token(raw)
        if not cleaned:
            raise ValueError("BRADY_API_TOKEN must be configured before starting the API.")
        self.expected_token = cleaned
        self._ticket_lock = threading.Lock()
        self._ws_tickets: dict[str, float] = {}

    def issue_ws_ticket(self, ttl_seconds: float = 60.0) -> str:
        """Issue a short-lived single-use WebSocket ticket so permanent API tokens stay out of URLs."""
        ticket = secrets.token_urlsafe(24)
        now = time.monotonic()
        with self._ticket_lock:
            expired = [k for k, exp in self._ws_tickets.items() if exp <= now]
            for k in expired:
                self._ws_tickets.pop(k, None)
            self._ws_tickets[ticket] = now + max(10.0, min(300.0, float(ttl_seconds)))
        return ticket

    def consume_ws_ticket(self, candidate: str | None) -> bool:
        if not isinstance(candidate, str) or not candidate.strip():
            return False
        clean = candidate.strip()
        now = time.monotonic()
        with self._ticket_lock:
            exp = self._ws_tickets.pop(clean, None)
        return exp is not None and exp > now

    def matches(self, candidate: str | None) -> bool:
        cleaned = _clean_secret_token(candidate)
        if not cleaned:
            return False
        return secrets.compare_digest(cleaned, self.expected_token)

    def verify_http(self, authorization: str | None = Header(default=None)) -> str:
        if not authorization or not authorization.lower().startswith("bearer "):
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Missing or invalid Bearer token.",
                headers={"WWW-Authenticate": "Bearer"},
            )
        token = authorization[7:].strip()
        if not self.matches(token):
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid API token.",
                headers={"WWW-Authenticate": "Bearer"},
            )
        return token

    def verify_websocket(self, websocket: WebSocket) -> bool:
        auth_header = websocket.headers.get("authorization")
        if auth_header and auth_header.lower().startswith("bearer "):
            if self.matches(auth_header[7:].strip()):
                return True
        ticket = websocket.query_params.get("ticket")
        if ticket and self.consume_ws_ticket(ticket):
            return True
        query_token = websocket.query_params.get("token")
        return self.matches(query_token)
