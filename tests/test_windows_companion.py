from io import BytesIO
import math
import struct
import wave

from intelligence.speaker_auth import UNKNOWN_SPEAKER_REPLY, SpeakerAuthenticator
from interfaces.windows_node.companion import WindowsCompanion, extract_wake_command


def _make_wav(freq_hz: float, duration_s: float = 0.4, sr: int = 16000) -> bytes:
    samples = [int(12000 * math.sin(2.0 * math.pi * freq_hz * i / sr)) for i in range(int(sr * duration_s))]
    buf = BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(struct.pack(f"<{len(samples)}h", *samples))
    return buf.getvalue()


def test_extract_wake_command_variants():
    assert extract_wake_command("Hey Brady open VS Code") == (True, "open VS Code")
    assert extract_wake_command("Hey, Brady: check my tasks") == (True, "check my tasks")
    assert extract_wake_command("hey brady") == (True, "")
    assert extract_wake_command("what time is it") == (False, "what time is it")


def test_windows_companion_wake_word_followup_window_and_speaker_gate():
    owner_wav = _make_wav(190.0)
    stranger_wav = _make_wav(1650.0)

    auth = SpeakerAuthenticator(threshold=0.80, fallback_passphrase="blue sky")
    auth.enroll_owner([owner_wav])

    dispatched: list[str] = []
    spoken: list[str] = []
    now = [100.0]

    companion = WindowsCompanion(
        command_handler=lambda cmd: dispatched.append(cmd) or {"reply": f"Executed: {cmd}"},
        speaker_auth=auth,
        tts_speaker=lambda text: spoken.append(text) or True,
        follow_up_window_seconds=10.0,
        require_speaker_auth=True,
        speak_replies=True,
        clock=lambda: now[0],
    )

    # 1. Stranger tries 'Hey Brady' -> blocked before command handler runs!
    stranger_res = companion.handle_voice_input(
        stranger_wav,
        transcript="Hey Brady shut down the computer",
    )
    assert stranger_res["verified"] is False
    assert stranger_res["reply"] == UNKNOWN_SPEAKER_REPLY
    assert dispatched == []

    # 2. Owner ambient speech WITHOUT wake word and closed window -> ignored
    ambient_res = companion.handle_voice_input(owner_wav, transcript="Nice weather today")
    assert ambient_res["handled"] is False
    assert dispatched == []

    # 3. Owner says just 'Hey Brady' -> opens 10s follow-up conversation window
    wake_only = companion.handle_voice_input(owner_wav, transcript="Hey Brady")
    assert wake_only["listening_for_follow_up"] is True
    assert companion.is_follow_up_active() is True

    # 4. Within 10s window, owner speaks follow-up without repeating 'Hey Brady'
    now[0] += 4.0
    followup = companion.handle_voice_input(owner_wav, transcript="Check my reminders")
    assert followup["handled"] is True
    assert dispatched == ["Check my reminders"]
    assert spoken[-1] == "Executed: Check my reminders"

    # 5. After window expires (+11s), another phrase without 'Hey Brady' is ignored again
    now[0] += 11.0
    expired_res = companion.handle_voice_input(owner_wav, transcript="Delete downloads")
    assert expired_res["handled"] is False
    assert dispatched == ["Check my reminders"]


def test_windows_companion_server_notifications_and_redaction():
    spoken: list[str] = []
    companion = WindowsCompanion(
        command_handler=lambda cmd: {"reply": "ok"},
        require_speaker_auth=False,
        speak_replies=True,
        tts_speaker=lambda text: spoken.append(text) or True,
    )

    note = companion.handle_server_event(
        {
            "type": "job_completed",
            "job": {"id": 7, "result_text": "Done! api_key=secret_xyz_999"},
        },
        announce=True,
    )
    assert note is not None
    assert "secret_xyz_999" not in note.body
    assert "[REDACTED_SECRET]" in note.body
    assert len(companion.pop_notifications()) == 1
    assert spoken


def test_windows_companion_handles_flat_job_events_and_requires_token():
    import pytest
    from interfaces.windows_node.companion import run_cli_companion

    companion = WindowsCompanion(
        command_handler=lambda cmd: {"reply": "ok"},
        require_speaker_auth=False,
    )
    note_ok = companion.handle_server_event({
        "type": "job_completed",
        "job_id": 9,
        "result": "Finished task cleanly.",
    })
    assert note_ok is not None
    assert "#9" in note_ok.title
    assert "Finished task cleanly." in note_ok.body

    note_err = companion.handle_server_event({
        "type": "job_failed",
        "job_id": 10,
        "error": "Timeout password=secret_pw",
    })
    assert note_err is not None
    assert "#10" in note_err.title
    assert "secret_pw" not in note_err.body

    with pytest.raises(ValueError, match="BRADY_API_TOKEN"):
        run_cli_companion(api_token="")


def test_desktop_host_helpers_and_toggle_live_mic(tmp_path, monkeypatch):
    from types import SimpleNamespace
    import pytest
    import interfaces.windows_node.desktop_host as desktop_host_mod
    from interfaces.windows_node.desktop_host import (
        BradyDesktopHost,
        create_tray_icon_image,
        find_desktop_executable,
    )

    idle_img = create_tray_icon_image(active=False)
    active_img = create_tray_icon_image(active=True)
    assert idle_img.size == (64, 64)
    assert active_img.size == (64, 64)
    assert idle_img.tobytes() != active_img.tobytes()

    with pytest.raises(ValueError, match="BRADY_API_TOKEN"):
        BradyDesktopHost(api_token="")

    rel_exe = tmp_path / "Release" / "brady_mobile.exe"
    dbg_exe = tmp_path / "Debug" / "brady_mobile.exe"
    monkeypatch.setattr(desktop_host_mod, "DEFAULT_DESKTOP_EXE", rel_exe)
    monkeypatch.setattr(desktop_host_mod, "DEBUG_DESKTOP_EXE", dbg_exe)
    assert find_desktop_executable() is None

    dbg_exe.parent.mkdir(parents=True)
    dbg_exe.write_bytes(b"debug-exe")
    assert find_desktop_executable() == dbg_exe

    rel_exe.parent.mkdir(parents=True)
    rel_exe.write_bytes(b"release-exe")
    assert find_desktop_executable() == rel_exe

    toasts: list[tuple[str, str]] = []
    monkeypatch.setattr(desktop_host_mod, "show_windows_toast", lambda t, b: toasts.append((t, b)) or True)

    voice_running = {"value": False}
    posts: list[str] = []

    def fake_get(url, headers=None, timeout=None):
        if url.endswith("/health"):
            return SimpleNamespace(status_code=200, json=lambda: {"status": "ok"})
        if url.endswith("/voice/status"):
            return SimpleNamespace(status_code=200, json=lambda: {"live_running": voice_running["value"]})
        raise AssertionError(f"Unexpected GET {url}")

    def fake_post(url, json=None, headers=None, timeout=None):
        posts.append(url)
        if url.endswith("/voice/live/start"):
            voice_running["value"] = True
            return SimpleNamespace(status_code=200, json=lambda: {"live_running": True})
        if url.endswith("/voice/live/stop"):
            voice_running["value"] = False
            return SimpleNamespace(status_code=200, json=lambda: {"live_running": False})
        raise AssertionError(f"Unexpected POST {url}")

    monkeypatch.setattr(desktop_host_mod.requests, "get", fake_get)
    monkeypatch.setattr(desktop_host_mod.requests, "post", fake_post)

    host = BradyDesktopHost(api_url="http://127.0.0.1:9999", api_token="tok-123", desktop_exe=rel_exe)
    host._tray = SimpleNamespace(icon=None, stop=lambda: None)

    # Core already healthy -> does not spawn subprocess
    host.ensure_core_running()
    assert host._core_proc is None

    # Core healthy but running with a DIFFERENT BRADY_API_TOKEN -> fail loudly instead of silently getting 401s
    def fake_get_mismatch(url, headers=None, timeout=None):
        if url.endswith("/health"):
            return SimpleNamespace(status_code=200, json=lambda: {"status": "ok"})
        if url.endswith("/voice/status"):
            return SimpleNamespace(status_code=401, json=lambda: {"detail": "Invalid API token."})
        raise AssertionError(f"Unexpected GET {url}")

    monkeypatch.setattr(desktop_host_mod.requests, "get", fake_get_mismatch)
    with pytest.raises(RuntimeError, match="DIFFERENT BRADY_API_TOKEN"):
        host.ensure_core_running()
    monkeypatch.setattr(desktop_host_mod.requests, "get", fake_get)

    assert host.toggle_live_mic() is True
    assert posts[-1].endswith("/voice/live/start")
    assert host.toggle_live_mic() is False
    assert posts[-1].endswith("/voice/live/stop")
    assert len(toasts) == 2

    # Launch UI process and ensure shutdown cleans up cleanly
    class _FakeWindowToolkit:
        def list_open_windows(self):
            return []

    import tools.window_tools as window_tools_mod
    monkeypatch.setattr(window_tools_mod, "WindowToolkit", _FakeWindowToolkit)

    spawned: list[dict] = []

    class _FakeProc:
        def __init__(self, cmd, cwd=None, env=None, shell=False):
            self.terminated = False
            spawned.append({"cmd": cmd, "cwd": cwd, "env": env, "proc": self})

        def poll(self):
            return 0 if self.terminated else None

        def terminate(self):
            self.terminated = True

    monkeypatch.setattr(desktop_host_mod.subprocess, "Popen", _FakeProc)
    host.open_or_focus_ui()
    assert len(spawned) == 1
    assert spawned[0]["cmd"] == [str(rel_exe)]
    assert spawned[0]["env"]["BRADY_API_URL"] == "http://127.0.0.1:9999"
    assert spawned[0]["env"]["BRADY_API_TOKEN"] == "tok-123"

    host.shutdown()
    assert spawned[0]["proc"].terminated is True


def test_desktop_host_watchdog_and_restart_budget(tmp_path, monkeypatch):
    from types import SimpleNamespace
    import threading
    import time
    import interfaces.windows_node.desktop_host as desktop_host_mod
    from interfaces.windows_node.desktop_host import BradyDesktopHost

    toasts: list[tuple[str, str]] = []
    monkeypatch.setattr(desktop_host_mod, "show_windows_toast", lambda t, b: toasts.append((t, b)) or True)

    host = BradyDesktopHost(api_url="http://127.0.0.1:9998", api_token="tok-wd", desktop_exe=tmp_path / "none.exe")
    host._tray = SimpleNamespace(icon=None, stop=lambda: None)

    restarted = {"n": 0}
    restarted_ev = threading.Event()

    def fake_ensure():
        restarted["n"] += 1
        host._core_proc = SimpleNamespace(poll=lambda: None, terminate=lambda: None, wait=lambda timeout=2: 0)
        restarted_ev.set()

    monkeypatch.setattr(host, "ensure_core_running", fake_ensure)

    # Budget allows 5 restarts within 300s and blocks the 6th
    host._restart_timestamps = [100.0, 110.0, 120.0, 130.0, 140.0]
    assert host._can_auto_restart(now=200.0) is False
    assert host._can_auto_restart(now=401.0) is True

    # Reset and trigger watchdog on a crashed _core_proc
    host._restart_timestamps = []
    host._core_proc = SimpleNamespace(poll=lambda: 1)
    wd = threading.Thread(target=host._core_watchdog_loop, kwargs={"poll_seconds": 0.02}, daemon=True)
    wd.start()
    assert restarted_ev.wait(timeout=2.0) is True
    assert restarted["n"] == 1
    deadline = time.monotonic() + 1.0
    while time.monotonic() < deadline and not any(title == "Brady Core Recovered" for title, _ in toasts):
        time.sleep(0.01)
    assert any(title == "Brady Core Recovered" for title, _ in toasts)

    host.shutdown()
    wd.join(timeout=1.0)
    assert wd.is_alive() is False

    # Exhaust budget -> emits single stopped warning toast and refuses extra restart
    host._shutting_down = False
    host._restart_timestamps = [time.monotonic()] * 5
    host._restart_budget_warned = False
    before = restarted["n"]
    assert host._recover_core_safely(count_toward_budget=True, announce=True) is False
    assert host._recover_core_safely(count_toward_budget=True, announce=True) is False
    assert restarted["n"] == before
    assert sum(1 for title, _ in toasts if title == "Brady Core Stopped") == 1
