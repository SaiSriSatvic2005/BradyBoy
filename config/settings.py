import os
from dataclasses import dataclass
from pathlib import Path
from dotenv import load_dotenv

load_dotenv()

PROJECT_ROOT = Path(__file__).resolve().parents[1]


@dataclass(frozen=True)
class Settings:
    """Central configuration for Brady (like a locked control panel)."""

    gemini_api_key: str = os.getenv("GEMINI_API_KEY", "")
    default_model: str = os.getenv("BRADY_MODEL", "gemini-3.5-flash-lite")
    max_tool_rounds: int = int(os.getenv("BRADY_MAX_TOOL_ROUNDS", "5"))
    project_root: Path = PROJECT_ROOT


settings = Settings()