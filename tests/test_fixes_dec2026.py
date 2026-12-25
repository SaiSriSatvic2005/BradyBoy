from io import BytesIO
import math
from pathlib import Path
import struct
import threading
import time
from types import SimpleNamespace
import wave

from fastapi.testclient import TestClient

from agent.brain import BradyBrain
from intelligence.speaker_auth import SpeakerAuthenticator
from intelligence.voice import classify_active_task_voice_command
import interfaces.api.app as app_mod
from interfaces.windows_node.desktop_widget import (
    _render_expanded_ring_frame,
    _sample_is_light_at,
)
from tools.file_tools import FileToolkit
from tools.paint_tools import PaintToolkit


def _make_wav(freq_hz: float = 220.0, duration_s: float = 0.25, sr: int = 16000) -> bytes:
    samples = [int(10000 * math.sin(2.0 * math.pi * freq_hz * i / sr)) for i in range(int(sr * duration_s))]
    buf = BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(struct.pack(f"<{len(samples)}h", *samples))
    return buf.getvalue()


def test_flutter_window_allows_user_screenshots():
    cpp = Path("mobile/windows/runner/flutter_window.cpp").read_text(encoding="utf-8")
    assert "WDA_EXCLUDEFROMCAPTURE" not in cpp
    assert "SetWindowDisplayAffinity(hwnd, WDA_NONE)" in cpp


def test_classify_active_task_voice_command_stop_and_overlay():
    # Stop task (keeps live mic ON!)
    for phrase in ("stop", "Stop painting", "brady stop", "cancel that", "abort", "halt", "stop the task"):
        res = classify_active_task_voice_command(phrase)
        assert res["action"] == "stop_task", f"{phrase} -> {res}"

    # Stop entire live mic assistant
    for phrase in ("stop listening", "turn off mic", "mute mic", "bye brady", "brady shutdown"):
        res = classify_active_task_voice_command(phrase)
        assert res["action"] == "stop_assistant", f"{phrase} -> {res}"

    # Overlay replace (stop current task immediately and run replacement)
    rep1 = classify_active_task_voice_command("instead draw a star")
    assert rep1["action"] == "overlay_replace" and "draw a star" in rep1["command"].lower()
    rep2 = classify_active_task_voice_command("stop and open notepad")
    assert rep2["action"] == "overlay_replace" and "open notepad" in rep2["command"].lower()
    rep3 = classify_active_task_voice_command("no, draw a circle")
    assert rep3["action"] == "overlay_replace" and "draw a circle" in rep3["command"].lower()

    # Overlay append (queue extra command to run after current task)
    app1 = classify_active_task_voice_command("also open notepad")
    assert app1["action"] == "overlay_append" and "open notepad" in app1["command"].lower()
    app2 = classify_active_task_voice_command("after that check the time")
    assert app2["action"] == "overlay_append" and "check the time" in app2["command"].lower()

    # Noise / hallucinations ignored so painting isn't killed by stray sounds
    for noise in ("", "   ", "hmm", "uh", "thank you"):
        assert classify_active_task_voice_command(noise)["action"] == "ignore"


def test_paint_live_draw_aborts_immediately_on_interrupt(tmp_path):
    drags: list[tuple[int, int, int, int]] = []
    flag = {"stop": False}

    class _InterruptingGui:
        def drag(self, start_x: int, start_y: int, end_x: int, end_y: int, interrupt_check=None):
            drags.append((start_x, start_y, end_x, end_y))
            if len(drags) >= 1:
                flag["stop"] = True

        def click_at(self, x: int, y: int, button: str = "tap"):
            pass

    fake_win_tk = SimpleNamespace(
        list_open_windows=lambda: [{
            "handle": 42,
            "title": "Untitled - Paint",
            "process_name": "mspaint.exe",
            "bounds": {"left": 0, "top": 0, "width": 1000, "height": 700},
        }],
        backend=SimpleNamespace(focus_handle=lambda _h: True),
    )

    ptk = PaintToolkit(
        FileToolkit([tmp_path]),
        window_toolkit=fake_win_tk,
        gui_toolkit=_InterruptingGui(),
        process_launcher=lambda _c: None,
        interrupt_check=lambda: flag["stop"],
    )
    res = ptk.live_draw(
        [
            {"type": "line", "x0": 0.1, "y0": 0.1, "x1": 0.9, "y1": 0.1},
            {"type": "line", "x0": 0.1, "y0": 0.3, "x1": 0.9, "y1": 0.3},
            {"type": "line", "x0": 0.1, "y0": 0.5, "x1": 0.9, "y1": 0.5},
        ],
        launch_if_closed=False,
        stroke_delay=0.0,
    )
    assert res["interrupted"] is True
    assert res["drawn_live"] is False
    assert len(drags) == 1


def test_widget_show_endpoint_and_high_contrast_option_orbs(tmp_path):
    fake_llm = SimpleNamespace(mode="hybrid", cloud=SimpleNamespace(api_key="", model="gemini-3.1-flash-lite"))
    brain = BradyBrain(llm_client=fake_llm, allowed_roots=[tmp_path])
    app = app_mod.create_app(
        brain=brain,
        api_token="widget-tok",
        enable_reminder_loop=False,
        speaker_auth=SpeakerAuthenticator(embedder=lambda _b: [1.0, 0.0], threshold=0.5),
    )
    hdr = {"Authorization": "Bearer widget-tok"}
    with TestClient(app) as client:
        assert client.post("/widget/show").status_code == 401
        r0 = client.get("/widget/settings", headers=hdr)
        assert r0.status_code == 200
        n0 = r0.json()["show_nonce"]

        r1 = client.post("/widget/show", headers=hdr)
        assert r1.status_code == 200
        assert r1.json()["desktop_widget_enabled"] is True
        assert r1.json()["show_nonce"] == n0 + 1

    # Verify desktop widget option orbs render cleanly with label badges in both dark & light themes
    opts = [
        {"id": "mic", "label": "Live Mic: ON", "active": True},
        {"id": "chat", "label": "Mini Side Chat", "active": False},
        {"id": "cmd", "label": "Quick 1-Turn Command", "active": False},
        {"id": "voice", "label": "Voice & Speech Style", "active": False},
        {"id": "docx", "label": "Analyze Website → Word Doc", "active": False},
        {"id": "screen", "label": "Explain My Screen", "active": False},
        {"id": "open", "label": "Open Brady Studio", "active": False},
    ]
    for is_light in (False, True):
        img, hits = _render_expanded_ring_frame(
            320, opts, progress=1.0, hovered_idx=1, angle_deg=0.0,
            online=True, live_active=True, logo_img=None, is_light=is_light,
        )
        assert img.size == (320, 320)
        assert len(hits) == 7
    assert isinstance(_sample_is_light_at(100, 100, orb_size=92), bool)


def test_concurrent_live_mic_stops_ongoing_paint_task_without_stopping_mic(tmp_path):
    task_started = threading.Event()
    task_aborted = threading.Event()
    vad_step = {"n": 0}
    wav_paint = _make_wav(210.0)
    wav_stop = _make_wav(320.0)
    stop_release = threading.Event()

    def fake_vad():
        vad_step["n"] += 1
        if vad_step["n"] == 1:
            return wav_paint
        if vad_step["n"] == 2:
            assert task_started.wait(timeout=3.0)
            return wav_stop
        stop_release.wait(timeout=5.0)
        return None

    class _SeqSTT:
        def __init__(self):
            self.calls = 0

        def set_model(self, _m):
            return _m

        def ensure_ready_nonblocking(self):
            return True

        def transcribe_wav(self, wav_bytes: bytes) -> str:
            self.calls += 1
            return "draw a painting" if wav_bytes == wav_paint else "stop painting"

    class _DummyTTS:
        is_speaking = False
        provider = "edge"
        preset_name = "batman"
        voice = "batman"

        def speak(self, _t):
            return True

        def stop(self):
            return None

    class _SlowPaintLLM:
        mode = "cloud"

        def generate(self, *args, **kwargs):
            return SimpleNamespace(
                function_calls=[SimpleNamespace(name="slow_paint", args={})],
                candidates=[],
                text=None,
            )

    brain = BradyBrain(llm_client=_SlowPaintLLM(), allowed_roots=[tmp_path])

    def slow_paint_tool():
        task_started.set()
        for _ in range(80):
            if brain.engine.is_interrupted():
                task_aborted.set()
                return {"interrupted": True}
            time.sleep(0.025)
        return {"interrupted": False}

    brain.registry.register("slow_paint", "Simulates a live paint loop", slow_paint_tool, risk_tier="SAFE_READ")

    app = app_mod.create_app(
        brain=brain,
        api_token="live-stop-tok",
        enable_reminder_loop=False,
        speaker_auth=SpeakerAuthenticator(embedder=lambda _b: [1.0, 0.0], threshold=0.4),
        tts_engine=_DummyTTS(),
        local_stt=_SeqSTT(),
        vad_recorder=fake_vad,
        concurrent_live_listener=True,
    )
    hdr = {"Authorization": "Bearer live-stop-tok"}

    with TestClient(app) as client:
        assert client.post("/voice/settings", json={"wake_word_enabled": False}, headers=hdr).status_code == 200
        assert client.post("/voice/live/start", headers=hdr).status_code == 200
        assert task_aborted.wait(timeout=4.0), "Ongoing task was NOT aborted by live voice 'stop painting'!"
        # Live mic MUST still be running so the user can give their next command immediately!
        st = client.get("/voice/status", headers=hdr).json()
        assert st["live_running"] is True
        stop_release.set()
        assert client.post("/voice/live/stop", headers=hdr).status_code == 200
