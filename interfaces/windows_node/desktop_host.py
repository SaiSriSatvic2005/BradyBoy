import base64
import ctypes
from ctypes import wintypes
import os
from pathlib import Path
import queue
import subprocess
import sys
import threading
import time
from typing import Callable

from PIL import Image, ImageDraw
import requests

from config.settings import APP_ROOT, IS_PACKAGED, PROJECT_ROOT, settings
from core.safety import redact_secrets

_ORIG_REQUESTS_GET = requests.get
_ORIG_REQUESTS_POST = requests.post
_TOAST_QUEUE: queue.Queue[tuple[str, str]] = queue.Queue(maxsize=32)
_TOAST_WORKER_LOCK = threading.Lock()
_TOAST_WORKER_STARTED = False

HOST_MUTEX_NAME = "Local\\BradyAIAssistantHost"
WIDGET_MUTEX_NAME = "Local\\BradyAIAssistantWidget"


def acquire_named_mutex(name: str) -> tuple[int | None, bool]:
    """Acquire a per-session Win32 named mutex with 64-bit HANDLE safety and use_last_error=True."""
    if sys.platform != "win32":
        return None, False
    from core.win32_types import acquire_mutex_win32

    return acquire_mutex_win32(name)


def release_named_mutex(handle: int | None) -> None:
    if sys.platform != "win32" or not handle:
        return
    try:
        ctypes.windll.kernel32.CloseHandle(handle)
    except Exception:
        pass


def _show_error_dialog(title: str, message: str) -> None:
    if sys.platform == "win32":
        try:
            ctypes.windll.user32.MessageBoxW(None, str(message), str(title), 0x10)
            return
        except Exception:
            pass
    show_windows_toast(title, message)


PACKAGED_DESKTOP_EXE = APP_ROOT / "ui" / "brady_mobile.exe"
PACKAGED_SIBLING_EXE = APP_ROOT / "brady_mobile.exe"
DEFAULT_DESKTOP_EXE = (
    PROJECT_ROOT
    / "mobile"
    / "build"
    / "windows"
    / "x64"
    / "runner"
    / "Release"
    / "brady_mobile.exe"
)
DEBUG_DESKTOP_EXE = (
    PROJECT_ROOT
    / "mobile"
    / "build"
    / "windows"
    / "x64"
    / "runner"
    / "Debug"
    / "brady_mobile.exe"
)


def find_desktop_executable() -> Path | None:
    for candidate in (PACKAGED_DESKTOP_EXE, PACKAGED_SIBLING_EXE, DEFAULT_DESKTOP_EXE, DEBUG_DESKTOP_EXE):
        if candidate.is_file():
            return candidate
    return None


def create_tray_icon_image(active: bool = False) -> Image.Image:
    """Load the Brady sloth silhouette tray icon (falling back to generated badge if missing)."""
    size = 64
    candidates = [
        APP_ROOT / "Brady.ico",
        APP_ROOT / "_internal" / "packaging" / "Brady.ico",
        APP_ROOT / "packaging" / "Brady_tray.png",
        APP_ROOT / "packaging" / "Brady.ico",
        PROJECT_ROOT / "packaging" / "Brady_tray.png",
        PROJECT_ROOT / "packaging" / "Brady.ico",
    ]
    for path in candidates:
        if path.is_file():
            try:
                img = Image.open(path).convert("RGBA").resize((size, size), Image.Resampling.LANCZOS)
                if active:
                    draw = ImageDraw.Draw(img)
                    draw.rounded_rectangle((1, 1, size - 2, size - 2), radius=14, outline=(34, 211, 238, 255), width=4)
                return img
            except Exception:
                continue

    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    bg = (14, 116, 144, 255) if active else (49, 46, 129, 255)
    ring = (34, 211, 238, 255) if active else (129, 140, 248, 255)
    draw.ellipse((4, 4, size - 4, size - 4), fill=bg, outline=ring, width=4)
    draw.rectangle((21, 18, 27, 46), fill=(255, 255, 255, 255))
    draw.pieslice((24, 18, 43, 33), -90, 90, fill=(255, 255, 255, 255))
    draw.pieslice((24, 31, 45, 46), -90, 90, fill=(255, 255, 255, 255))
    return img


def _emit_windows_toast_sync(title: str, body: str) -> bool:
    """Display a Windows toast notification safely via UTF-8 Base64 PowerShell."""
    if sys.platform != "win32":
        return False
    clean_title = redact_secrets((title or "Brady AI").strip())[:120]
    clean_body = redact_secrets((body or "").strip())[:240]
    t_b64 = base64.b64encode(clean_title.encode("utf-8")).decode("ascii")
    b_b64 = base64.b64encode(clean_body.encode("utf-8")).decode("ascii")
    ps = (
        "[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime] | Out-Null; "
        "[Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom.XmlDocument, ContentType = WindowsRuntime] | Out-Null; "
        f"$t = [System.Text.Encoding]::UTF8.GetString([System.Convert]::FromBase64String('{t_b64}')); "
        f"$b = [System.Text.Encoding]::UTF8.GetString([System.Convert]::FromBase64String('{b_b64}')); "
        "$xml = [Windows.UI.Notifications.ToastNotificationManager]::GetTemplateContent([Windows.UI.Notifications.ToastTemplateType]::ToastText02); "
        "$nodes = $xml.GetElementsByTagName('text'); "
        "$nodes.Item(0).AppendChild($xml.CreateTextNode($t)) | Out-Null; "
        "$nodes.Item(1).AppendChild($xml.CreateTextNode($b)) | Out-Null; "
        "$toast = [Windows.UI.Notifications.ToastNotification]::new($xml); "
        "[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier('Brady.Desktop').Show($toast)"
    )
    try:
        creation_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        res = subprocess.run(
            ["powershell", "-NoProfile", "-Command", ps],
            capture_output=True,
            timeout=6,
            creationflags=creation_flags,
            shell=False,
        )
        return res.returncode == 0
    except Exception:
        return False


def _toast_worker_loop() -> None:
    while True:
        title, body = _TOAST_QUEUE.get()
        try:
            _emit_windows_toast_sync(title, body)
        except Exception:
            pass
        finally:
            _TOAST_QUEUE.task_done()


def _ensure_toast_worker() -> None:
    global _TOAST_WORKER_STARTED
    with _TOAST_WORKER_LOCK:
        if _TOAST_WORKER_STARTED:
            return
        threading.Thread(target=_toast_worker_loop, daemon=True, name="brady-toast-worker").start()
        _TOAST_WORKER_STARTED = True


def show_windows_toast(title: str, body: str, *, blocking: bool = False) -> bool:
    """Queue a non-blocking Windows toast notification on a dedicated background worker."""
    if sys.platform != "win32":
        return False
    if blocking:
        return _emit_windows_toast_sync(title, body)
    _ensure_toast_worker()
    try:
        _TOAST_QUEUE.put_nowait((title, body))
        return True
    except queue.Full:
        return False


class GlobalHotkeyListener:
    """Win32 RegisterHotKey listener for Alt+Space (with Ctrl+Alt+Space fallback)."""

    WM_HOTKEY = 0x0312
    WM_QUIT = 0x0012
    MOD_ALT = 0x0001
    MOD_CONTROL = 0x0002
    MOD_NOREPEAT = 0x4000
    VK_SPACE = 0x20

    def __init__(self, on_trigger: Callable[[], None]):
        self.on_trigger = on_trigger
        self._thread: threading.Thread | None = None
        self._thread_id: int | None = None
        self._stop = threading.Event()
        self.registered_label = "Alt+Space"

    def start(self) -> None:
        if sys.platform != "win32" or (self._thread and self._thread.is_alive()):
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, daemon=True, name="brady-hotkey")
        self._thread.start()

    def _run(self) -> None:
        user32 = ctypes.windll.user32
        kernel32 = ctypes.windll.kernel32
        self._thread_id = int(kernel32.GetCurrentThreadId())

        hotkey_id = 1
        ok = bool(user32.RegisterHotKey(None, hotkey_id, self.MOD_ALT | self.MOD_NOREPEAT, self.VK_SPACE))
        if not ok:
            self.registered_label = "Ctrl+Alt+Space"
            ok = bool(
                user32.RegisterHotKey(
                    None,
                    hotkey_id,
                    self.MOD_CONTROL | self.MOD_ALT | self.MOD_NOREPEAT,
                    self.VK_SPACE,
                )
            )
        if not ok:
            return

        msg = wintypes.MSG()
        try:
            while not self._stop.is_set():
                ret = user32.GetMessageW(ctypes.byref(msg), None, 0, 0)
                if ret <= 0:
                    break
                if msg.message == self.WM_HOTKEY:
                    try:
                        self.on_trigger()
                    except Exception:
                        pass
        finally:
            user32.UnregisterHotKey(None, hotkey_id)

    def stop(self) -> None:
        self._stop.set()
        if sys.platform == "win32" and self._thread_id is not None:
            try:
                ctypes.windll.user32.PostThreadMessageW(self._thread_id, self.WM_QUIT, 0, 0)
            except Exception:
                pass


class BradyDesktopHost:
    """
    Coordinates the Brady FastAPI Core process, Flutter Windows Desktop UI,
    System Tray icon, and Alt+Space global hotkey.
    """

    def __init__(
        self,
        api_url: str | None = None,
        api_token: str | None = None,
        desktop_exe: Path | None = None,
    ):
        host = "127.0.0.1" if settings.api_host in {"0.0.0.0", "::"} else settings.api_host
        self.api_url = (api_url or f"http://{host}:{settings.api_port}").rstrip("/")
        self.api_token = (api_token if api_token is not None else settings.api_token).strip()
        if not self.api_token:
            raise ValueError("BRADY_API_TOKEN must be configured in .env before launching Brady Desktop.")
        self.desktop_exe = desktop_exe or find_desktop_executable()
        self._core_proc: subprocess.Popen | None = None
        self._ui_proc: subprocess.Popen | None = None
        self._core_lock = threading.Lock()
        self._stop_event = threading.Event()
        self._shutting_down = False
        self._restart_timestamps: list[float] = []
        self._restart_budget_warned = False
        self._watchdog_thread: threading.Thread | None = None
        self._http_tls = threading.local()
        self._last_ui_spawn_at = 0.0
        self._widget = None
        self._tray = None
        self._icon_cache: dict[bool, Image.Image] = {}
        self._overlay = None
        self._spotlight = None
        self._ws_sync_thread: threading.Thread | None = None
        self._hotkey = GlobalHotkeyListener(self.open_spotlight_bar)

    def _get_tray_icon(self, active: bool = False) -> Image.Image:
        key = bool(active)
        cached = self._icon_cache.get(key)
        if cached is None:
            cached = create_tray_icon_image(active=key)
            self._icon_cache[key] = cached
        return cached

    def open_spotlight_bar(self) -> None:
        if self._spotlight is None:
            from interfaces.windows_node.spotlight_bar import SpotlightCommandBar

            self._spotlight = SpotlightCommandBar(
                api_url=self.api_url,
                api_token=self.api_token,
                on_open_studio=self.open_or_focus_ui,
                on_single_mic=self.trigger_single_mic_turn,
            )
        self._spotlight.toggle()

    def _start_ws_sync_listener(self) -> None:
        if self._ws_sync_thread is not None and self._ws_sync_thread.is_alive():
            return

        def _worker() -> None:
            while not self._shutting_down:
                try:
                    import websocket  # type: ignore[import-untyped]
                except Exception:
                    return
                try:
                    import json
                    from urllib.parse import quote

                    ticket = ""
                    try:
                        tr = self._http_post(f"{self.api_url}/auth/ws_ticket", headers=self._headers, timeout=3.0)
                        if tr.status_code == 200:
                            ticket = str(tr.json().get("ticket") or "")
                    except Exception:
                        ticket = ""
                    if not ticket:
                        if self._stop_event.wait(3.0):
                            break
                        continue
                    ws_base = self.api_url.replace("https://", "wss://").replace("http://", "ws://")
                    ws = websocket.create_connection(f"{ws_base}/ws/chat?ticket={quote(ticket, safe='')}", timeout=60.0)
                    try:
                        while not self._shutting_down:
                            try:
                                raw = ws.recv()
                            except websocket.WebSocketTimeoutException:
                                ws.ping()
                                continue
                            if not raw:
                                break

                            msg = json.loads(raw)
                            mtype = msg.get("type")
                            if mtype == "voice_partial":
                                ptxt = str(msg.get("text") or "").strip()
                                if ptxt and self._overlay is not None:
                                    self._overlay.show_caption(f"Hearing: {ptxt}", tone="listening", duration_ms=1400)
                            elif mtype == "voice_status":
                                if isinstance(msg.get("live_running"), bool):
                                    live = bool(msg["live_running"])
                                    if self._tray is not None:
                                        self._tray.icon = self._get_tray_icon(active=live)
                                    if self._overlay is not None:
                                        self._overlay.set_edge_state("listening" if live else "idle")
                                txt = str(msg.get("message") or "").strip()
                                if txt and self._overlay is not None:
                                    self._overlay.show_caption(txt, tone="listening", duration_ms=1800)
                            elif mtype == "overlay_event" and self._overlay is not None:
                                ev = msg.get("event")
                                if isinstance(ev, dict):
                                    self._overlay.emit(ev)
                            elif mtype == "turn_interrupted" and self._overlay is not None:
                                self._overlay.set_edge_state("paused" if msg.get("paused_by_user") else "idle")
                                self._overlay.show_caption(str(msg.get("message") or "Stopped"), tone="paused", duration_ms=2600)
                    finally:
                        ws.close()
                except Exception:
                    if self._stop_event.wait(3.0):
                        break

        self._ws_sync_thread = threading.Thread(target=_worker, daemon=True, name="brady-host-ws-sync")
        self._ws_sync_thread.start()

    def _get_session(self) -> requests.Session:
        sess = getattr(self._http_tls, "session", None)
        if sess is None:
            sess = requests.Session()
            self._http_tls.session = sess
        return sess

    def _http_get(self, url: str, **kwargs):
        if requests.get is not _ORIG_REQUESTS_GET:
            return requests.get(url, **kwargs)
        return self._get_session().get(url, **kwargs)

    def _http_post(self, url: str, **kwargs):
        if requests.post is not _ORIG_REQUESTS_POST:
            return requests.post(url, **kwargs)
        return self._get_session().post(url, **kwargs)

    @property
    def _headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.api_token}"}

    def is_core_healthy(self) -> bool:
        try:
            resp = self._http_get(f"{self.api_url}/health", timeout=1.5)
            return resp.status_code == 200
        except Exception:
            return False

    def _log_host(self, message: str) -> None:
        try:
            log_dir = PROJECT_ROOT / "logs"
            log_dir.mkdir(parents=True, exist_ok=True)
            stamp = time.strftime("%Y-%m-%d %H:%M:%S")
            with open(log_dir / "desktop_host.log", "a", encoding="utf-8", errors="replace") as fh:
                fh.write(f"[{stamp}] {redact_secrets(message)}\n")
        except Exception:
            pass

    def ensure_core_running(self, timeout_seconds: float = 75.0) -> None:
        with self._core_lock:
            if self.is_core_healthy():
                try:
                    auth_resp = requests.get(
                        f"{self.api_url}/voice/status",
                        headers=self._headers,
                        timeout=2.5,
                    )
                    if auth_resp.status_code in {401, 403}:
                        raise RuntimeError(
                            f"Another Brady Core instance is already running at {self.api_url} "
                            "with a DIFFERENT BRADY_API_TOKEN (for example, dev repo server vs installed Brady.exe). "
                            "Close the other Brady instance and relaunch."
                        )
                except RuntimeError:
                    raise
                except Exception:
                    pass
                return
            if self._shutting_down:
                return
            if IS_PACKAGED:
                cmd = [str(Path(sys.executable).resolve()), "--core"]
            else:
                python_exe = Path(sys.executable)
                if python_exe.name.lower() == "pythonw.exe":
                    candidate = python_exe.with_name("python.exe")
                    if candidate.is_file():
                        python_exe = candidate
                cmd = [str(python_exe), "-m", "interfaces.api"]
            env = {
                **os.environ,
                "BRADY_API_TOKEN": self.api_token,
                "BRADY_DATA_DIR": str(PROJECT_ROOT),
                "BRADY_DB_PATH": str(PROJECT_ROOT / "database" / "brady_memory.db"),
            }
            creation_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            log_dir = PROJECT_ROOT / "logs"
            log_dir.mkdir(parents=True, exist_ok=True)
            # Only spawn a new Core if none is currently alive from a previous cold start
            if self._core_proc is None or self._core_proc.poll() is not None:
                self._log_host(f"Starting Brady Core subprocess: {cmd}")
                core_log = open(log_dir / "desktop_core.log", "a", encoding="utf-8", errors="replace")
                try:
                    self._core_proc = subprocess.Popen(
                        cmd,
                        cwd=str(PROJECT_ROOT),
                        env=env,
                        stdout=core_log,
                        stderr=subprocess.STDOUT,
                        creationflags=creation_flags,
                        shell=False,
                    )
                finally:
                    core_log.close()
            t0 = time.monotonic()
            deadline = t0 + timeout_seconds
            while time.monotonic() < deadline:
                if self._shutting_down:
                    return
                if self.is_core_healthy():
                    elapsed = time.monotonic() - t0
                    self._log_host(f"Brady Core ready in {elapsed:.1f}s.")
                    self._restart_budget_warned = False
                    return
                if self._core_proc is not None and self._core_proc.poll() is not None:
                    code = self._core_proc.returncode
                    self._log_host(f"Brady Core exited early with code {code}.")
                    raise RuntimeError(
                        f"Brady FastAPI Core exited unexpectedly during startup (code {code}; check {log_dir / 'desktop_core.log'})."
                    )
                time.sleep(0.35)
            self._log_host(f"Timed out after {timeout_seconds:.0f}s waiting for Brady Core.")
            raise TimeoutError("Timed out waiting for Brady FastAPI Core to become ready.")

    def _can_auto_restart(self, now: float | None = None, window_seconds: float = 300.0, max_restarts: int = 5) -> bool:
        ts = time.monotonic() if now is None else now
        self._restart_timestamps = [t for t in self._restart_timestamps if (ts - t) < window_seconds]
        return len(self._restart_timestamps) < max_restarts

    def _recover_core_safely(self, *, count_toward_budget: bool = False, announce: bool = True) -> bool:
        if self._shutting_down:
            return False
        if count_toward_budget:
            now = time.monotonic()
            if not self._can_auto_restart(now=now):
                if not self._restart_budget_warned:
                    self._restart_budget_warned = True
                    show_windows_toast(
                        "Brady Core Stopped",
                        "Brady Core restarted too many times. Check desktop_core.log and click Open Brady to retry.",
                    )
                return False
            self._restart_timestamps.append(now)
        try:
            self.ensure_core_running()
            if self._tray is not None:
                self._tray.icon = self._get_tray_icon(active=False)
            if announce and not self._shutting_down:
                show_windows_toast("Brady Core Recovered", "Brady Core restarted automatically.")
            return True
        except Exception as err:
            if not self._shutting_down:
                show_windows_toast("Brady Core Error", redact_secrets(str(err)))
            return False

    def _core_watchdog_loop(self, poll_seconds: float = 5.0) -> None:
        consecutive_offline = 0
        while not self._shutting_down:
            if self._stop_event.wait(poll_seconds):
                break
            if self._shutting_down:
                break
            proc = self._core_proc
            if proc is not None and proc.poll() is not None:
                consecutive_offline = 0
                self._recover_core_safely(count_toward_budget=True, announce=True)
                continue
            if proc is None and not self.is_core_healthy():
                consecutive_offline += 1
                if consecutive_offline >= 2:
                    consecutive_offline = 0
                    self._recover_core_safely(count_toward_budget=True, announce=True)
                continue
            consecutive_offline = 0

    def open_or_focus_ui(self) -> bool:
        if not self._shutting_down and not self.is_core_healthy():
            threading.Thread(
                target=self._recover_core_safely,
                kwargs={"count_toward_budget": False, "announce": True},
                daemon=True,
            ).start()
        try:
            from tools.window_tools import WindowToolkit

            win_tk = WindowToolkit()
            for win in win_tk.list_open_windows():
                proc = str(win.get("process_name") or "").lower()
                title = str(win.get("title") or "").strip()
                title_l = title.lower()
                # NEVER match Brady.exe or "Brady Widget" — that is the floating orb, NOT Brady Studio!
                if proc == "brady.exe" or title_l == "brady widget":
                    continue
                if proc == "brady_mobile.exe" or title == "Brady AI Assistant":
                    hwnd = int(win["handle"])
                    if sys.platform == "win32":
                        try:
                            user32 = ctypes.windll.user32
                            if user32.IsIconic(hwnd):
                                user32.ShowWindow(hwnd, 9)  # SW_RESTORE
                        except Exception:
                            pass
                    win_tk.backend.focus_handle(hwnd)
                    self._log_host(f"Focused existing Brady Studio window (hwnd={hwnd}, proc={proc}).")
                    return True
        except Exception as err:
            self._log_host(f"Window focus lookup error: {err}")

        exe = self.desktop_exe or find_desktop_executable()
        if exe is None or not exe.is_file():
            msg = (
                "Brady Studio UI (ui\\brady_mobile.exe) was not found.\n\n"
                "If you shared only Brady.exe, please run the full installer "
                "(BradyAI-Setup-2.0.0.exe) so the Studio UI and runtime libraries are installed."
            )
            self._log_host(f"Missing Brady Studio executable (checked packaged & dev paths).")
            threading.Thread(
                target=_show_error_dialog,
                args=("Brady Studio UI Missing", msg),
                daemon=True,
            ).start()
            return False

        # Guard against double-click spawning 2 Studio windows during startup,
        # without permanently locking out relaunches if a prior process got stuck without a window.
        if (
            self._ui_proc is not None
            and self._ui_proc.poll() is None
            and (time.monotonic() - self._last_ui_spawn_at) < 6.0
        ):
            self._log_host("Brady Studio launch already in progress; waiting.")
            return True

        env = {
            **os.environ,
            "BRADY_API_URL": self.api_url,
            "BRADY_API_TOKEN": self.api_token,
            "BRADY_DATA_DIR": str(PROJECT_ROOT),
        }
        try:
            proc = subprocess.Popen([str(exe)], cwd=str(exe.parent), env=env, shell=False)
            self._ui_proc = proc
            self._last_ui_spawn_at = time.monotonic()
            self._log_host(f"Launched Brady Studio UI: {exe} (pid={proc.pid})")

            def _watch_ui_exit() -> None:
                time.sleep(2.0)
                code = proc.poll()
                if code is not None and code != 0 and not self._shutting_down:
                    hint = (
                        " (missing Visual C++ runtime DLL?)"
                        if code in (-1073741515, 3221225781)
                        else ""
                    )
                    err = (
                        f"Brady Studio exited immediately with code {code}{hint}.\n"
                        f"Executable: {exe}\n\n"
                        "Install the Microsoft Visual C++ 2015–2022 Redistributable (x64) "
                        "or reinstall using BradyAI-Setup-2.0.0.exe."
                    )
                    self._log_host(err)
                    _show_error_dialog("Brady Studio Failed to Start", err)

            threading.Thread(target=_watch_ui_exit, daemon=True, name="brady-ui-watch").start()
            return True
        except Exception as err:
            err_msg = redact_secrets(f"Failed to launch Brady Studio ({exe}): {err}")
            self._log_host(err_msg)
            threading.Thread(
                target=_show_error_dialog,
                args=("Brady Studio Launch Error", err_msg),
                daemon=True,
            ).start()
            return False

    def toggle_live_mic(self) -> bool:
        try:
            if not self.is_core_healthy():
                self.ensure_core_running()
            st = requests.get(f"{self.api_url}/voice/status", headers=self._headers, timeout=4).json()
            running = bool(st.get("live_running"))
            endpoint = "/voice/live/stop" if running else "/voice/live/start"
            res = requests.post(f"{self.api_url}{endpoint}", headers=self._headers, timeout=6).json()
            new_state = bool(res.get("live_running"))
            if self._tray is not None:
                self._tray.icon = self._get_tray_icon(active=new_state)
            show_windows_toast(
                "Brady Live Mic",
                "Always-on listening is ACTIVE." if new_state else "Live listening paused.",
            )
            return new_state
        except Exception as err:
            show_windows_toast("Brady Voice Error", str(err))
            return False

    def trigger_single_mic_turn(self) -> None:
        def _worker():
            try:
                requests.post(f"{self.api_url}/voice/mic", json={}, headers=self._headers, timeout=45)
            except Exception as err:
                show_windows_toast("Brady Mic Error", str(err))

        threading.Thread(target=_worker, daemon=True).start()

    def show_floating_widget(self) -> bool:
        try:
            requests.post(
                f"{self.api_url}/widget/show",
                headers=self._headers,
                timeout=2.0,
            )
        except Exception:
            pass
        if self._widget is None:
            return self.toggle_floating_widget()
        if hasattr(self._widget, "show_now"):
            self._widget.show_now()
            return True
        if not self._widget._visible.is_set():
            return bool(self._widget.toggle_visibility())
        return True

    def toggle_floating_widget(self) -> bool:
        if self._widget is None:
            from interfaces.windows_node.desktop_widget import FloatingDesktopWidget

            def _status_probe() -> tuple[bool, bool]:
                try:
                    r = requests.get(f"{self.api_url}/voice/status", headers=self._headers, timeout=1.5)
                    if r.status_code == 200:
                        return True, bool(r.json().get("live_running"))
                    return False, False
                except Exception:
                    return False, False

            self._widget = FloatingDesktopWidget(
                on_open_ui=self.open_or_focus_ui,
                on_toggle_mic=self.toggle_live_mic,
                on_single_mic=self.trigger_single_mic_turn,
                status_provider=_status_probe,
                api_url=self.api_url,
                api_token=self.api_token,
            )
            self._widget.start()
            return True
        return bool(self._widget.toggle_visibility())

    def shutdown(self) -> None:
        self._shutting_down = True
        self._stop_event.set()
        self._hotkey.stop()
        if self._overlay is not None:
            try:
                self._overlay.stop()
            except Exception:
                pass
        if self._widget is not None:
            try:
                self._widget.stop()
            except Exception:
                pass
        try:
            requests.post(f"{self.api_url}/voice/live/stop", headers=self._headers, timeout=2)
        except Exception:
            pass
        if self._ui_proc is not None and self._ui_proc.poll() is None:
            try:
                self._terminate_tree(self._ui_proc)
            except Exception:
                pass
        if self._core_proc is not None and self._core_proc.poll() is None:
            try:
                self._terminate_tree(self._core_proc)
            except Exception:
                pass
        if self._tray is not None:
            try:
                self._tray.stop()
            except Exception:
                pass

    @staticmethod
    def _terminate_tree(proc: subprocess.Popen) -> None:
        pid = getattr(proc, "pid", None)
        children = []
        if isinstance(pid, int) and pid > 0:
            try:
                import psutil

                children = psutil.Process(pid).children(recursive=True)
            except Exception:
                children = []

        proc.terminate()
        for child in children:
            try:
                child.terminate()
            except Exception:
                pass

        try:
            proc.wait(timeout=2)
        except Exception:
            pass

        if proc.poll() is not None:
            return
        if sys.platform == "win32" and isinstance(pid, int) and pid > 0:
            creation_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            try:
                subprocess.run(
                    ["taskkill", "/PID", str(pid), "/T", "/F"],
                    capture_output=True,
                    timeout=4,
                    creationflags=creation_flags,
                    shell=False,
                )
            except Exception:
                pass
            for child in children:
                try:
                    if child.is_running():
                        child.kill()
                except Exception:
                    pass

    def run(self, open_ui_on_start: bool = True, *, _mutex_held: bool = False) -> None:
        import pystray

        mutex_handle = None
        if not _mutex_held:
            mutex_handle, already_running = acquire_named_mutex(HOST_MUTEX_NAME)
            if already_running:
                self._log_host("Brady host mutex already held — focusing Studio & showing widget instead of spawning duplicate orb.")
                self.show_floating_widget()
                if open_ui_on_start:
                    self.open_or_focus_ui()
                release_named_mutex(mutex_handle)
                return

        self._shutting_down = False
        self._stop_event.clear()
        # Establish Per-Monitor DPI awareness BEFORE launching any Tk UI thread
        # so floating widget, overlay, and spotlight all share exact physical pixel coordinates.
        try:
            from tools.computer_tools import ensure_dpi_aware

            ensure_dpi_aware()
        except Exception:
            pass
        self._hotkey.start()
        # Start click-through visual overlay (0% CPU when hidden)
        try:
            from interfaces.windows_node.screen_overlay import ScreenOverlay

            self._overlay = ScreenOverlay()
            self._overlay.start()
        except Exception as err:
            self._log_host(f"Screen overlay unavailable: {err}")
        # Start desktop widget immediately so it is ALWAYS accessible even while Core warms up
        try:
            self.toggle_floating_widget()
        except Exception as err:
            self._log_host(f"Failed to start floating desktop widget: {err}")
            show_windows_toast("Brady Widget Error", redact_secrets(str(err)))

        try:
            self.ensure_core_running()
        except TimeoutError as err:
            self._log_host(f"Core slow to start (continuing with watchdog retry): {err}")
            show_windows_toast("Brady Core Starting", "Core is taking longer to warm up — retrying automatically.")
        except RuntimeError as err:
            self._log_host(f"Core startup warning: {err}")
            show_windows_toast("Brady Core Warning", redact_secrets(str(err)))

        self._watchdog_thread = threading.Thread(target=self._core_watchdog_loop, daemon=True)
        self._watchdog_thread.start()
        self._start_ws_sync_listener()
        if open_ui_on_start:
            self.open_or_focus_ui()

        menu = pystray.Menu(
            pystray.MenuItem("Open Brady", lambda _icon, _item: self.open_or_focus_ui(), default=True),
            pystray.MenuItem(f"Quick Command ({self._hotkey.registered_label})", lambda _icon, _item: self.open_spotlight_bar()),
            pystray.MenuItem("Show Desktop Widget", lambda _icon, _item: self.show_floating_widget()),
            pystray.MenuItem("Hide / Toggle Widget", lambda _icon, _item: self.toggle_floating_widget()),
            pystray.MenuItem("Toggle Live Mic", lambda _icon, _item: self.toggle_live_mic()),
            pystray.MenuItem("1-Turn Voice Command", lambda _icon, _item: self.trigger_single_mic_turn()),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("Quit Brady", lambda _icon, _item: self.shutdown()),
        )
        self._tray = pystray.Icon(
            "brady_desktop",
            self._get_tray_icon(active=False),
            f"Brady AI ({self._hotkey.registered_label} for Quick Command)",
            menu,
        )
        try:
            self._tray.run()
        finally:
            self.shutdown()
            release_named_mutex(mutex_handle)


def main() -> None:
    log_dir = PROJECT_ROOT / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    log_file = log_dir / "desktop_host.log"
    if sys.stdout is None or sys.stderr is None:
        stream = open(log_file, "a", encoding="utf-8", errors="replace")
        if sys.stdout is None:
            sys.stdout = stream
        if sys.stderr is None:
            sys.stderr = stream
    try:
        host = BradyDesktopHost()
        host.run(open_ui_on_start=True)
    except Exception as err:
        import traceback

        traceback.print_exc()
        show_windows_toast("Brady Desktop Error", redact_secrets(str(err)))
        raise


if __name__ == "__main__":
    main()
