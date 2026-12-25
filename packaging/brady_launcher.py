import copy
import ctypes
import multiprocessing
import os
from pathlib import Path
import secrets
import sqlite3
import sys
import traceback


def _bootstrap_first_run_env(env_path: Path) -> None:
    """Create a clean per-user .env with a random BRADY_API_TOKEN BEFORE importing config.settings."""
    env_path.parent.mkdir(parents=True, exist_ok=True)
    if env_path.is_file():
        lines = env_path.read_text(encoding="utf-8", errors="replace").splitlines()
        has_token = any(
            ln.strip().startswith("BRADY_API_TOKEN=")
            and ln.strip().split("=", 1)[1].replace("\ufeff", "").strip().strip('"').strip("'")
            for ln in lines
        )
        if not has_token:
            out = [
                ln for ln in lines
                if not ln.strip().startswith("BRADY_API_TOKEN=")
            ]
            out.append(f"BRADY_API_TOKEN={secrets.token_urlsafe(32)}")
            tmp = env_path.with_suffix(".env.tmp")
            tmp.write_text("\n".join(out) + "\n", encoding="utf-8")
            tmp.replace(env_path)
        return

    defaults = [
        "GEMINI_API_KEY=",
        f"BRADY_API_TOKEN={secrets.token_urlsafe(32)}",
        "BRADY_API_HOST=0.0.0.0",
        "BRADY_API_PORT=8765",
        "BRADY_BRAIN_MODE=hybrid",
        "BRADY_STT_MODEL=tiny.en",
        "BRADY_TTS_PROVIDER=edge",
        "BRADY_TTS_VOICE=batman",
    ]
    tmp = env_path.with_suffix(".env.tmp")
    tmp.write_text("\n".join(defaults) + "\n", encoding="utf-8")
    tmp.replace(env_path)


def _resolve_data_dir() -> Path:
    raw = os.environ.get("BRADY_DATA_DIR", "").strip()
    if raw:
        return Path(raw).resolve()
    local_app = os.environ.get("LOCALAPPDATA", "").strip()
    base = Path(local_app) if local_app else Path.home()
    return (base / "BradyAI").resolve()


def _resolve_schema_path() -> Path:
    candidates: list[Path] = []
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        candidates.append(Path(meipass) / "database" / "schema.sql")
    exe_dir = Path(sys.executable).resolve().parent
    candidates.extend([
        exe_dir / "_internal" / "database" / "schema.sql",
        exe_dir / "database" / "schema.sql",
        Path(__file__).resolve().parents[1] / "database" / "schema.sql",
    ])
    for path in candidates:
        if path.is_file():
            return path
    raise FileNotFoundError(f"Bundled schema.sql not found (checked: {[str(p) for p in candidates]}).")


def _ensure_database_schema(db_path: Path, schema_path: Path) -> None:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    sql = schema_path.read_text(encoding="utf-8")
    conn = sqlite3.connect(str(db_path), timeout=5.0)
    try:
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("PRAGMA busy_timeout = 5000")
        conn.executescript(sql)
        conn.commit()
    finally:
        conn.close()


def _redirect_stdio_to_log(log_path: Path) -> None:
    log_path.parent.mkdir(parents=True, exist_ok=True)
    stream = open(log_path, "a", encoding="utf-8", errors="replace", buffering=1)
    if sys.stdout is None:
        sys.stdout = stream
    if sys.stderr is None:
        sys.stderr = stream


def _show_error_box(title: str, message: str) -> None:
    if sys.platform == "win32":
        try:
            ctypes.windll.user32.MessageBoxW(None, str(message), str(title), 0x10)
            return
        except Exception:
            pass
    try:
        sys.stderr.write(f"{title}: {message}\n")
    except Exception:
        pass


def _log_line(log_path: Path, msg: str) -> None:
    import datetime

    try:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        stamp = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        with open(log_path, "a", encoding="utf-8", errors="replace") as fh:
            fh.write(f"[{stamp}] {msg}\n")
    except Exception:
        pass


def _run_core(data_dir: Path) -> None:
    log_path = data_dir / "logs" / "desktop_core.log"
    _redirect_stdio_to_log(log_path)
    _log_line(log_path, "Starting Brady Core process...")
    import uvicorn
    import uvicorn.config

    from config.settings import settings
    from intelligence.speaker_auth import SpeakerAuthenticator
    from interfaces.api.app import create_app

    log_cfg = copy.deepcopy(uvicorn.config.LOGGING_CONFIG)
    for fmt in log_cfg.get("formatters", {}).values():
        if isinstance(fmt, dict):
            fmt["use_colors"] = False

    _log_line(log_path, f"Creating FastAPI app on {settings.api_host}:{settings.api_port}...")
    app = create_app(
        speaker_auth=SpeakerAuthenticator.create_advanced(threshold=settings.speaker_threshold)
    )
    _log_line(log_path, "Launching uvicorn server...")
    uvicorn.run(
        app,
        host=settings.api_host,
        port=settings.api_port,
        use_colors=False,
        log_config=log_cfg,
    )


def _acquire_single_instance_mutex() -> tuple[int | None, bool]:
    """Return (handle, already_running) using a 64-bit-safe per-session Win32 named mutex."""
    from core.win32_types import acquire_mutex_win32

    return acquire_mutex_win32("Local\\BradyAIAssistantHost")


def _close_win32_handle(handle: int | None) -> None:
    if sys.platform != "win32" or not handle:
        return
    try:
        from core.win32_types import get_win32_libs

        _user32, kernel32, _gdi32 = get_win32_libs()
        kernel32.CloseHandle(handle)
    except Exception:
        pass


def _run_host(data_dir: Path, *, open_ui_on_start: bool = True) -> None:
    log_path = data_dir / "logs" / "desktop_host.log"
    _redirect_stdio_to_log(log_path)
    from interfaces.windows_node.desktop_host import BradyDesktopHost

    mutex_handle, already_running = _acquire_single_instance_mutex()
    host = BradyDesktopHost()
    if already_running:
        _log_line(log_path, "Brady host already running — focusing UI and raising desktop widget.")
        try:
            import requests

            requests.post(
                f"{host.api_url}/widget/show",
                headers={"Authorization": f"Bearer {host.api_token}"},
                timeout=2.0,
            )
        except Exception:
            pass
        if open_ui_on_start:
            host.open_or_focus_ui()
        _close_win32_handle(mutex_handle)
        return

    try:
        host.run(open_ui_on_start=open_ui_on_start, _mutex_held=True)
    finally:
        _close_win32_handle(mutex_handle)


def main() -> None:
    multiprocessing.freeze_support()
    data_dir = _resolve_data_dir()
    args = sys.argv[1:]
    is_core = "--core" in args
    start_background = "--background" in args
    log_name = "desktop_core.log" if is_core else "desktop_host.log"

    try:
        (data_dir / "database").mkdir(parents=True, exist_ok=True)
        (data_dir / "logs").mkdir(parents=True, exist_ok=True)
        (data_dir / "Pictures").mkdir(parents=True, exist_ok=True)

        os.environ.setdefault("BRADY_DATA_DIR", str(data_dir))
        db_path = Path(os.environ.get("BRADY_DB_PATH") or (data_dir / "database" / "brady_memory.db"))
        os.environ.setdefault("BRADY_DB_PATH", str(db_path))

        # Initialize clean per-user .env (random BRADY_API_TOKEN) and empty DB schema
        # BEFORE importing config.settings so Settings() sees the generated token on launch #1.
        _bootstrap_first_run_env(data_dir / ".env")
        from dotenv import load_dotenv

        load_dotenv(dotenv_path=data_dir / ".env", override=False)
        _ensure_database_schema(db_path, _resolve_schema_path())

        if is_core:
            _run_core(data_dir)
        else:
            _run_host(data_dir, open_ui_on_start=not start_background)
    except Exception as exc:
        log_path = data_dir / "logs" / log_name
        try:
            log_path.parent.mkdir(parents=True, exist_ok=True)
            with open(log_path, "a", encoding="utf-8", errors="replace") as fh:
                fh.write("\n=== FATAL STARTUP ERROR ===\n")
                fh.write(traceback.format_exc())
        except Exception:
            pass
        _show_error_box(
            "Brady AI Assistant — Startup Error",
            f"{exc}\n\nDetails saved to:\n{log_path}",
        )
        raise SystemExit(1)


if __name__ == "__main__":
    main()
