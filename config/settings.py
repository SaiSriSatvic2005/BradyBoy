import os
from dataclasses import dataclass
from pathlib import Path
from dotenv import load_dotenv

load_dotenv()

PROJECT_ROOT = Path(__file__).resolve().parents[1]


def _load_allowed_roots() -> tuple[Path, ...]:
    raw = os.getenv("BRADY_ALLOWED_ROOTS", "").strip()
    if raw:
        return tuple(Path(p.strip()) for p in raw.split(os.pathsep) if p.strip())
    return (PROJECT_ROOT, Path.home() / "Downloads")


@dataclass(frozen=True)
class Settings:
    """Central configuration for Brady (like a locked control panel)."""

    gemini_api_key: str = os.getenv("GEMINI_API_KEY", "")
    default_model: str = os.getenv("BRADY_MODEL", "gemini-3.5-flash-lite")
    max_tool_rounds: int = int(os.getenv("BRADY_MAX_TOOL_ROUNDS", "5"))
    project_root: Path = PROJECT_ROOT
    allowed_file_roots: tuple[Path, ...] = _load_allowed_roots()
    api_token: str = os.getenv("BRADY_API_TOKEN", "")
    api_host: str = os.getenv("BRADY_API_HOST", "127.0.0.1")
    api_port: int = int(os.getenv("BRADY_API_PORT", "8765"))


settings = Settings()