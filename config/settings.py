import os
import secrets
import sys
from dataclasses import dataclass
from pathlib import Path
from dotenv import load_dotenv

IS_PACKAGED = bool(getattr(sys, "frozen", False))
APP_ROOT = Path(sys.executable).resolve().parent if IS_PACKAGED else Path(__file__).resolve().parents[1]
BUNDLE_ROOT = Path(getattr(sys, "_MEIPASS", APP_ROOT)) if IS_PACKAGED else APP_ROOT
DATA_ROOT = (
    Path(os.getenv("BRADY_DATA_DIR") or (Path(os.getenv("LOCALAPPDATA") or Path.home()) / "BradyAI")).resolve()
    if IS_PACKAGED
    else APP_ROOT
)
ENV_FILE = DATA_ROOT / ".env"

if IS_PACKAGED:
    DATA_ROOT.mkdir(parents=True, exist_ok=True)
    load_dotenv(dotenv_path=ENV_FILE, override=False)
else:
    load_dotenv()

PROJECT_ROOT = DATA_ROOT


def save_env_values(updates: dict[str, str], env_path: Path | None = None) -> Path:
    """Atomically update keys in .env while preserving existing entries (e.g. BRADY_API_TOKEN)."""
    target = Path(env_path or ENV_FILE)
    target.parent.mkdir(parents=True, exist_ok=True)
    cleaned: dict[str, str] = {}
    for k, v in updates.items():
        key = str(k).strip()
        if not key or not key.replace("_", "").isalnum():
            raise ValueError(f"Invalid environment variable name '{key}'.")
        val = str(v if v is not None else "").replace("\r", "").replace("\n", "").strip()
        cleaned[key] = val

    lines: list[str] = []
    if target.is_file():
        lines = target.read_text(encoding="utf-8", errors="replace").splitlines()

    seen: set[str] = set()
    out_lines: list[str] = []
    for raw in lines:
        stripped = raw.strip()
        if stripped and not stripped.startswith("#") and "=" in stripped:
            existing_key = stripped.split("=", 1)[0].strip()
            if existing_key in cleaned:
                out_lines.append(f"{existing_key}={cleaned[existing_key]}")
                seen.add(existing_key)
                continue
        out_lines.append(raw)

    for key, val in cleaned.items():
        if key not in seen:
            out_lines.append(f"{key}={val}")

    tmp = target.with_suffix(".env.tmp")
    tmp.write_text("\n".join(out_lines) + "\n", encoding="utf-8")
    tmp.replace(target)
    return target


def _clean_env_secret(raw: str | None) -> str:
    val = str(raw or "").replace("\ufeff", "").replace("\u200b", "").replace("\r", "").replace("\n", "").strip()
    if len(val) >= 2 and ((val[0] == '"' and val[-1] == '"') or (val[0] == "'" and val[-1] == "'")):
        val = val[1:-1].strip()
    return val


def ensure_first_run_env(env_path: Path | None = None) -> Path:
    """Ensure a clean user .env with a fresh random BRADY_API_TOKEN exists on first packaged launch."""
    target = Path(env_path or ENV_FILE)
    if target.is_file():
        # Guarantee BRADY_API_TOKEN is populated if an empty template was created
        text = target.read_text(encoding="utf-8", errors="replace")
        has_token = any(
            ln.strip().startswith("BRADY_API_TOKEN=") and _clean_env_secret(ln.strip().split("=", 1)[1])
            for ln in text.splitlines()
        )
        if has_token:
            return target
        save_env_values({"BRADY_API_TOKEN": secrets.token_urlsafe(32)}, env_path=target)
        return target

    defaults = {
        "GEMINI_API_KEY": "",
        "BRADY_API_TOKEN": secrets.token_urlsafe(32),
        "BRADY_API_HOST": "0.0.0.0",
        "BRADY_API_PORT": "8765",
        "BRADY_BRAIN_MODE": "hybrid",
        "BRADY_STT_MODEL": "tiny.en",
        "BRADY_TTS_PROVIDER": "edge",
        "BRADY_TTS_VOICE": "batman",
    }
    return save_env_values(defaults, env_path=target)


def _discover_windows_drives() -> list[Path]:
    import string

    drives: list[Path] = []
    if os.name == "nt":
        for letter in string.ascii_uppercase:
            root = Path(f"{letter}:\\")
            try:
                if root.exists():
                    drives.append(root)
            except OSError:
                continue
    return drives


def _load_allowed_roots() -> tuple[Path, ...]:
    raw = os.getenv("BRADY_ALLOWED_ROOTS", "").strip()
    if raw:
        return tuple(Path(p.strip()) for p in raw.split(os.pathsep) if p.strip())
    allow_all = os.getenv("BRADY_ALLOW_ALL_FILES", "true").strip().lower() not in {"0", "false", "no"}
    if allow_all and os.name == "nt":
        drives = _discover_windows_drives()
        if drives:
            return (PROJECT_ROOT, *drives)
    return (PROJECT_ROOT, Path.home() / "Downloads", Path.home() / "Pictures")


def _load_optional_float(env_name: str) -> float | None:
    raw = os.getenv(env_name, "").strip()
    return float(raw) if raw else None


@dataclass(frozen=True)
class Settings:
    """Central configuration for Brady (like a locked control panel)."""

    gemini_api_key: str = _clean_env_secret(os.getenv("GEMINI_API_KEY", ""))
    default_model: str = os.getenv("BRADY_MODEL", "gemini-3.1-flash-lite").strip()
    fallback_models: tuple[str, ...] = tuple(
        m.strip()
        for m in os.getenv(
            "BRADY_FALLBACK_MODELS",
            "gemini-3.1-flash-lite,gemini-3.5-flash-lite,gemini-3.6-flash",
        ).split(",")
        if m.strip()
    )
    gemini_live_model: str = os.getenv(
        "BRADY_GEMINI_LIVE_MODEL", "gemini-3.1-flash-live-preview"
    ).strip()
    cloud_timeout_seconds: float = float(os.getenv("BRADY_CLOUD_TIMEOUT", "20.0"))
    max_tool_rounds: int = int(os.getenv("BRADY_MAX_TOOL_ROUNDS", "15"))
    project_root: Path = PROJECT_ROOT
    allowed_file_roots: tuple[Path, ...] = _load_allowed_roots()
    api_token: str = _clean_env_secret(os.getenv("BRADY_API_TOKEN", ""))
    api_host: str = os.getenv("BRADY_API_HOST", "127.0.0.1")
    api_port: int = int(os.getenv("BRADY_API_PORT", "8765"))
    tts_provider: str = os.getenv("BRADY_TTS_PROVIDER", "edge").strip().lower()
    tts_voice: str = os.getenv("BRADY_TTS_VOICE", "batman").strip()
    tts_rate: str = os.getenv("BRADY_TTS_RATE", "+0%").strip()
    stt_provider: str = os.getenv("BRADY_STT_PROVIDER", "auto").strip().lower()
    stt_model: str = os.getenv("BRADY_STT_MODEL", "tiny.en").strip()
    speaker_auth_mode: str = os.getenv("BRADY_SPEAKER_AUTH", "auto").strip().lower()
    speaker_threshold: float | None = _load_optional_float("BRADY_SPEAKER_THRESHOLD")
    chrome_cdp_url: str = os.getenv("BRADY_CHROME_CDP_URL", "").strip()
    brain_mode: str = os.getenv("BRADY_BRAIN_MODE", "hybrid").strip().lower()
    local_llm_url: str = os.getenv("BRADY_LOCAL_LLM_URL", "http://127.0.0.1:11434").strip()
    local_vlm_model: str = os.getenv("BRADY_LOCAL_VLM_MODEL", "qwen3-vl:2b").strip()
    local_chat_model: str = os.getenv("BRADY_LOCAL_CHAT_MODEL", "").strip()


settings = Settings()