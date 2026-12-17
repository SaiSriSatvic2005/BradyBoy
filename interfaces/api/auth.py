import os
import secrets
from fastapi import Header, HTTPException, WebSocket, status

from config.settings import settings


class TokenVerifier:
    """Fail-closed Bearer token verifier for REST and WebSocket endpoints."""

    def __init__(self, expected_token: str | None = None):
        raw = expected_token if expected_token is not None else (os.getenv("BRADY_API_TOKEN") or settings.api_token)
        if not isinstance(raw, str) or not raw.strip():
            raise ValueError("BRADY_API_TOKEN must be configured before starting the API.")
        self.expected_token = raw.strip()

    def matches(self, candidate: str | None) -> bool:
        if not isinstance(candidate, str) or not candidate:
            return False
        return secrets.compare_digest(candidate, self.expected_token)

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
        query_token = websocket.query_params.get("token")
        return self.matches(query_token)
