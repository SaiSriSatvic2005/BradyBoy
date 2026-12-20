import io
import math
import os
import struct
from types import SimpleNamespace
import wave

from fastapi.testclient import TestClient
from google.genai import types
import numpy as np
import pytest

from agent.brain import BradyBrain
from core.safety import ApprovalRequiredError
from intelligence.fast_router import FastLocalRouter
from intelligence.local_vlm import HybridLLMClient, LocalVLMClient
from intelligence.speaker_auth import SpeakerAuthenticator
from intelligence.tts import TTSEngine, _apply_batman_dsp
from intelligence.voice import LocalWhisperSTT, VoiceAssistant, classify_local_voice_intent
from interfaces.api.app import create_app
from tools.doc_tools import DocToolkit
from tools.file_tools import FileToolkit
from tools.gui_tools import GuiToolkit
from tools.live_browser import LiveBrowserSession
from tools.uia_tools import UiaToolkit
from tools.window_tools import WindowToolkit


def _make_wav(freq_hz: float = 220.0, duration_s: float = 0.25) -> bytes:
    buf = io.BytesIO()
    sr = 16000
    n = int(sr * duration_s)
    samples = [int(8000 * math.sin(2.0 * math.pi * freq_hz * i / sr)) for i in range(n)]
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(struct.pack(f"<{len(samples)}h", *samples))
    return buf.getvalue()


class _FakeCall:
    def __init__(self, name: str, args: dict):
        self.name = name
        self.args = args


class _FakeResponse:
    def __init__(self, text: str = "", function_calls=None):
        self.text = text
        self.function_calls = function_calls or []
        parts = []
        if text:
            parts.append(types.Part.from_text(text=text))
        for call in self.function_calls:
            parts.append(types.Part.from_function_call(name=call.name, args=call.args))
        self.candidates = [SimpleNamespace(content=types.Content(role="model", parts=parts))]


class _ScriptedLLM:
    def __init__(self, responses):
        self._responses = list(responses)
        self.calls = 0

    def generate(self, contents, system_instruction="", tools=None, model=None):
        self.calls += 1
        return self._responses.pop(0)


def test_voice_bug_fixes_wake_stop_and_noise_suppression(tmp_path):
    # 1. 'Hey, ready shut down' and unrelated chatter MUST NOT trigger stop_assistant when not preceded by Brady
    for phrase in ("Hey, ready shut down", "now I will stop the video", "please shut down the stream"):
        intent = classify_local_voice_intent(phrase, wake_word="hey brady", require_wake_word=False)
        assert intent["action"] == "dispatch"

    # Explicit assistant stop still stops cleanly
    for stop_phrase in ("stop listening", "Hey Brady shutdown", "brady stop"):
        intent = classify_local_voice_intent(stop_phrase, wake_word="hey brady", require_wake_word=False)
        assert intent["handled_locally"] is True
        assert intent["action"] == "stop_assistant"

    # 2. Saying standalone 'Hey Brady' in always-listening mode does NOT speak TTS or block the mic
    wav = _make_wav()
    spoken: list[str] = []
    brain = BradyBrain(llm_client=_ScriptedLLM([]), allowed_roots=[tmp_path])
    stt = SimpleNamespace(transcribe_wav=lambda _b: "Hey, Brady")
    voice = VoiceAssistant(
        brain,
        speaker=lambda t: spoken.append(t) or True,
        local_stt=stt,
        wake_word_enabled=False,
    )
    wake_res = voice.handle_voice_bytes(wav, "audio/wav", speak_reply=True)
    assert wake_res.spoken_text == ""
    assert wake_res.tts_played is False
    assert spoken == []
    assert voice._active_until > 0

    # 3. Near-zero background noise (<0.15) is silently suppressed when suppress_low_similarity_noise=True
    auth = SpeakerAuthenticator(embedder=lambda _b: [1.0, 0.0, 0.0, 0.0], threshold=0.8)
    auth.enroll_owner([wav], label="owner", verify_existing=False)
    auth.embedder = lambda _b: [0.005, 0.999, 0.0, 0.0]
    voice_noisy = VoiceAssistant(
        brain,
        speaker=lambda t: spoken.append(t) or True,
        speaker_auth=auth,
        require_speaker_auth="auto",
        local_stt=SimpleNamespace(transcribe_wav=lambda _b: "random background cough"),
    )
    silent_res = voice_noisy.handle_voice_bytes(
        wav, "audio/wav", speak_reply=True, suppress_low_similarity_noise=True
    )
    assert silent_res.spoken_text == ""
    assert spoken == []

    # 4. LocalWhisperSTT model switching
    local_stt = LocalWhisperSTT("base.en")
    assert local_stt.model_name == "base.en"
    local_stt._start_background_download = lambda: None
    local_stt.set_model("tiny.en")
    assert local_stt.model_name == "tiny.en"


def test_api_clears_stale_heard_and_recovers_stuck_pending_approval(tmp_path, monkeypatch):
    wav = _make_wav()

    cur_vec = {"v": [1.0, 0.0, 0.0, 0.0]}
    auth = SpeakerAuthenticator(embedder=lambda _b: list(cur_vec["v"]), threshold=0.6)
    monkeypatch.setattr(auth, "active_engine_label", lambda: "neural_campplus_512")

    transcripts = iter(["lock my PC", "check status", "check status"])
    stt = SimpleNamespace(
        ensure_ready_nonblocking=lambda: None,
        transcribe_wav=lambda _b: next(transcripts),
    )

    class _DummyTTS:
        voice = "batman"
        preset_name = "batman"
        provider = "edge"
        is_speaking = False

        def set_voice(self, name):
            self.preset_name = name
            return name

        def set_provider(self, prov):
            self.provider = prov
            return prov

        def speak(self, text):
            return True

        def stop(self):
            return None

    llm = HybridLLMClient(
        _ScriptedLLM([
            _FakeResponse(function_calls=[_FakeCall("power_action", {"action": "lock"})]),
            _FakeResponse(text="All systems normal."),
        ]),
        mode="cloud",
    )
    brain = BradyBrain(llm_client=llm, allowed_roots=[tmp_path])
    app = create_app(
        brain=brain,
        api_token="v2-token",
        enable_reminder_loop=False,
        speaker_auth=auth,
        tts_engine=_DummyTTS(),
        local_stt=stt,
        vad_recorder=lambda: wav,
        mic_recorder=lambda duration_seconds=3.5: wav,
    )
    headers = {"Authorization": "Bearer v2-token"}

    with TestClient(app) as client:
        assert client.post("/speaker/enroll/mic", json={"phrases": 1}, headers=headers).status_code == 200

        # Turn 1: pauses cleanly on Tier-2 power_action approval
        cur_vec["v"] = [1.0, 0.0, 0.0, 0.0]
        t1 = client.post("/voice/mic", json={"speak": False}, headers=headers).json()
        assert t1["approval_request"]["tool"] == "power_action"
        assert t1["heard"] == "lock my PC"

        # Turn 2: blocked speaker while pending batch existed — clears stale approval and must NOT leak "lock my PC"!
        cur_vec["v"] = [0.0, 1.0, 0.0, 0.0]
        t2 = client.post("/voice/mic", json={"speak": False}, headers=headers).json()
        assert t2["heard"] == ""
        assert "familiar" in t2["reply"].lower()

        # Turn 3: owner's next command runs cleanly without stuck approval error
        cur_vec["v"] = [1.0, 0.0, 0.0, 0.0]
        t3 = client.post("/voice/mic", json={"speak": False}, headers=headers).json()
        assert t3["reply"] == "All systems normal."
        assert t3["heard"] == "check status"

        # Test new voice/brain speed controls
        upd = client.post(
            "/voice/settings",
            json={"fast_tts": True, "brain_mode": "hybrid", "prefer_local_vision": True, "local_vlm_model": "qwen3-vl:2b"},
            headers=headers,
        )
        assert upd.status_code == 200
        assert upd.json()["fast_tts"] is True
        assert upd.json()["local_vlm_model"] == "qwen3-vl:2b"
        assert client.get("/brain/status", headers=headers).status_code == 200


def test_tts_dsp_vectorized_and_fast_router(tmp_path):
    # Vectorized Batman DSP produces normalized float32 output cleanly
    sr = 24000
    tone = (0.3 * np.sin(2.0 * math.pi * 180.0 * np.arange(8000) / sr)).astype(np.float32)
    out = _apply_batman_dsp(tone, sr)
    assert out.ndim == 1
    assert len(out) > len(tone)
    assert float(np.max(np.abs(out))) <= 0.91

    tts = TTSEngine(provider="fast", fallback_speaker=lambda t: bool(t))
    assert tts.provider == "fast"
    assert tts.speak("Fast local response.") is True
    chunks = tts._split_tts_chunks("One short sentence. Second sentence here! " * 4)
    assert len(chunks) >= 2

    # FastLocalRouter executes simple commands with 0 LLM calls
    llm = _ScriptedLLM([])
    win_backend = SimpleNamespace(
        list_windows=lambda: [
            {"handle": 101, "title": "Slack", "raw_title": "Slack", "process_name": "slack.exe", "pid": 1, "bounds": {}, "is_minimized": False, "is_active": False, "is_sensitive": False},
            {"handle": 102, "title": "Notion", "raw_title": "Notion", "process_name": "notion.exe", "pid": 2, "bounds": {}, "is_minimized": False, "is_active": False, "is_sensitive": False},
        ],
        focus_handle=lambda _h: True,
        set_window_state=lambda _h, _a: True,
        get_work_area=lambda _h=None: {"left": 0, "top": 0, "width": 1920, "height": 1040},
        set_window_bounds=lambda _h, _l, _t, _w, _ht: True,
    )
    brain = BradyBrain(
        llm_client=llm,
        allowed_roots=[tmp_path],
        window_toolkit=WindowToolkit(win_backend),
    )
    router = FastLocalRouter(brain)

    r_time = router.try_execute("what time is it")
    assert r_time is not None and r_time.tool_events[0]["tool"] == "get_time"

    r_tile = router.try_execute("tile Slack and Notion side by side")
    assert r_tile is not None and r_tile.tool_events[0]["tool"] == "tile_windows"

    assert router.try_execute("open slack and also summarize my tasks") is None
    assert llm.calls == 0


def test_local_vlm_and_hybrid_router(monkeypatch):
    import intelligence.local_vlm as lv_mod

    seen_urls: list[str] = []

    def fake_get(url, timeout=None):
        seen_urls.append(url)
        if url.endswith("/api/tags"):
            return SimpleNamespace(status_code=200, json=lambda: {"models": [{"name": "qwen3-vl:2b"}]})
        raise AssertionError(url)

    def fake_post(url, json=None, timeout=None):
        seen_urls.append(url)
        return SimpleNamespace(
            status_code=200,
            raise_for_status=lambda: None,
            json=lambda: {
                "message": {
                    "content": "",
                    "tool_calls": [{"id": "c1", "function": {"name": "get_time", "arguments": {}}}],
                }
            },
        )

    monkeypatch.setattr(lv_mod.requests, "get", fake_get)
    monkeypatch.setattr(lv_mod.requests, "post", fake_post)

    local = LocalVLMClient("http://127.0.0.1:11434", model="qwen3-vl:2b")
    probe = local.is_available()
    assert probe["available"] is True
    assert "qwen3-vl:2b" in probe["models"]

    cloud = _ScriptedLLM([_FakeResponse(text="Cloud plan answer.")])
    hybrid = HybridLLMClient(cloud, local_client=local, mode="hybrid", prefer_local_vision=True)

    # Normal text turn -> uses cloud
    text_res = hybrid.generate([types.Content(role="user", parts=[types.Part.from_text(text="Plan day")])])
    assert text_res.text == "Cloud plan answer."
    assert cloud.calls == 1

    # Screenshot turn with prefer_local_vision=True -> routes locally!
    vis_res = hybrid.vision_generate([
        types.Content(
            role="user",
            parts=[
                types.Part.from_text(text="Click export"),
                types.Part.from_bytes(data=b"\x89PNG\r\n", mime_type="image/png"),
            ],
        )
    ])
    assert vis_res.function_calls[0].name == "get_time"
    assert cloud.calls == 1  # Cloud was NOT called for the screenshot!


def test_skydive_workflows_1_to_4_tools(tmp_path):
    # --- Workflow 1: Window tiling + UIA nested menu navigation ---
    moved: list[tuple[int, int, int, int, int]] = []
    fake_win_backend = SimpleNamespace(
        list_windows=lambda: [
            {"handle": 1, "title": "Slack", "raw_title": "Slack", "process_name": "slack.exe", "pid": 1, "bounds": {}, "is_minimized": False, "is_active": False, "is_sensitive": False},
            {"handle": 2, "title": "Notion", "raw_title": "Notion", "process_name": "notion.exe", "pid": 2, "bounds": {}, "is_minimized": False, "is_active": False, "is_sensitive": False},
            {"handle": 3, "title": "1Password", "raw_title": "1Password Vault", "process_name": "1p.exe", "pid": 3, "bounds": {}, "is_minimized": False, "is_active": False, "is_sensitive": True},
        ],
        focus_handle=lambda _h: True,
        set_window_state=lambda _h, _a: True,
        get_work_area=lambda _h=None: {"left": 0, "top": 0, "width": 1600, "height": 900},
        set_window_bounds=lambda h, l, t, w, ht: moved.append((h, l, t, w, ht)) or True,
    )
    wtk = WindowToolkit(fake_win_backend)
    tiled = wtk.tile_windows(["Slack", "Notion"], layout="split_50_50")
    assert tiled["tiled"] is True
    assert moved == [(1, 0, 0, 800, 900), (2, 800, 0, 800, 900)]
    with pytest.raises(PermissionError):
        wtk.snap_window("1Password", "left")

    clicked_menus: list[str] = []
    uia_backend = SimpleNamespace(
        inspect_controls=lambda h, max_elements=45, control_type=None: [],
        click_control=lambda h, q, ct=None: clicked_menus.append(q) or {"clicked_element": q},
        set_text_control=lambda *a, **k: {},
        read_window_text=lambda *a, **k: "",
    )
    utk = UiaToolkit(window_toolkit=wtk, backend=uia_backend)
    nav = utk.navigate_menu_path("Slack", ["View", "Show Waveforms", "Export 1080p"])
    assert nav["clicked_path"] == ["View", "Show Waveforms", "Export 1080p"]
    with pytest.raises(ApprovalRequiredError):
        utk.navigate_menu_path("Slack", ["File", "Send Message"])

    # --- Workflow 2 & 3: Clipboard, Focused Draft Guardrail, Browser Batch Form, Office Extract/Append/Slide ---
    clip = {"val": "old clipboard SECRET=abc"}
    hotkeys: list[list[str]] = []
    gui_backend = SimpleNamespace(
        screen_size=lambda: (1920, 1080),
        click=lambda *a: None,
        write=lambda *a, **k: None,
        hotkey=lambda keys: hotkeys.append(keys),
    )
    gtk = GuiToolkit(
        backend=gui_backend,
        window_title_getter=lambda: "Slack - General",
        clipboard_reader=lambda: clip["val"],
        clipboard_writer=lambda txt: clip.__setitem__("val", txt),
    )
    assert "old clipboard" in gtk.read_clipboard()["content"]
    assert "abc" not in gtk.read_clipboard()["content"]
    replaced = gtk.replace_focused_editor("Thanks team — I will share the updated draft shortly.", restore_clipboard=True)
    assert replaced["draft_only"] is True
    assert replaced["cursor_parked"] is True
    assert replaced["never_sent"] is True
    assert ["ctrl", "a"] in hotkeys and ["ctrl", "v"] in hotkeys

    # Browser batch form fills without submit
    filled_calls: list[tuple[str, str, bool]] = []
    browser_drv = SimpleNamespace(
        goto=lambda u: {"url": u, "title": "Portal"},
        click=lambda s: {},
        fill=lambda s, v, press_enter=False: filled_calls.append((s, v, press_enter)) or {"url": "https://portal.test"},
        press_key=lambda k: {},
        get_page_snapshot=lambda: {},
        close=lambda: None,
    )
    lbs = LiveBrowserSession(driver=browser_drv)
    batch_res = lbs.fill_form_batch([{"selector": "#company", "value": "Acme Co"}, {"selector": "#tax", "value": "99-1234"}])
    assert batch_res["filled_count"] == 2
    assert batch_res["submitted"] is False
    assert all(pe is False for _, _, pe in filled_calls)

    # Excel + PowerPoint real file read/write round-trip
    ftk = FileToolkit([tmp_path])
    dtk = DocToolkit(ftk)
    xlsx_path = tmp_path / "expenses.xlsx"
    app_res = dtk.append_excel_rows(str(xlsx_path), [["INV-101", "2026-12-18", 249.50]], sheet_name="Dec")
    assert app_res["appended_rows"] == 1
    xlsx_text = dtk.extract_document_text(str(xlsx_path))
    assert "INV-101" in xlsx_text["content"] and "249.5" in xlsx_text["content"]

    pptx_path = tmp_path / "deck.pptx"
    slide_res = dtk.create_slide_table(str(pptx_path), "Q4 Metrics", ["Metric", "Value"], [["Latency", "420ms"]])
    assert slide_res["slide_number"] == 1
    pptx_text = dtk.extract_document_text(str(pptx_path))
    assert "Q4 Metrics" in pptx_text["content"] and "420ms" in pptx_text["content"]

    # --- Workflow 4: Content-aware Smart Organize + Chronological Batch Rename + Undo ---
    dl = tmp_path / "Downloads"
    dl.mkdir()
    f_receipt = dl / "document(4).pdf.txt"  # use .txt content preview cleanly
    f_contract = dl / "agreement_scan.txt"
    f_design = dl / "Screenshot_2026.png"
    f_receipt.write_text("Invoice #442 Subtotal $120 Tax $12 Payment Paid", encoding="utf-8")
    f_contract.write_text("Master Services Agreement NDA clause party signature", encoding="utf-8")
    f_design.write_bytes(b"\x89PNG\r\n")

    plan = ftk.plan_smart_organize(str(dl), ["Receipts", "Design Assets", "Contracts"])
    by_name = {os.path.basename(m["src"]): m["category"] for m in plan["moves"]}
    assert by_name["document(4).pdf.txt"] == "Receipts"
    assert by_name["agreement_scan.txt"] == "Contracts"
    assert by_name["Screenshot_2026.png"] == "Design Assets"

    exec_org = ftk.execute_smart_organize(str(dl), ["Receipts", "Design Assets", "Contracts"])
    assert exec_org["moved_count"] == 3
    assert (dl / "Receipts" / "document(4).pdf.txt").is_file()
    reverted_org = ftk.undo_file_action(exec_org["undo_id"])
    assert reverted_org["success"] is True and f_receipt.is_file()

    # Batch rename chronologically + undo
    assets = tmp_path / "Assets"
    assets.mkdir()
    p1 = assets / "raw_b.jpg"
    p2 = assets / "raw_a.jpg"
    p1.write_bytes(b"img1")
    p2.write_bytes(b"img2")
    os.utime(p1, (1700000000, 1700000000))  # earlier
    os.utime(p2, (1700005000, 1700005000))  # later

    rename_res = ftk.execute_batch_rename(str(assets), label="Acme", start_index=1)
    assert rename_res["moved_count"] == 2
    renamed_files = sorted(f.name for f in assets.iterdir() if f.is_file())
    assert renamed_files[0].endswith("_Acme_01.jpg") and renamed_files[1].endswith("_Acme_02.jpg")
    reverted_ren = ftk.undo_file_action(rename_res["undo_id"])
    assert reverted_ren["success"] is True and p1.is_file() and p2.is_file()


def test_runtime_prefs_persistence_latency_uia_fallback_and_docx_ocr(tmp_path):
    # 1. Settings persistence across simulated FastAPI Core restarts
    brain1 = BradyBrain(
        llm_client=HybridLLMClient(_ScriptedLLM([_FakeResponse(text="First reply.")]), mode="cloud"),
        allowed_roots=[tmp_path],
    )
    app1 = create_app(
        brain=brain1,
        api_token="persist-tok",
        enable_reminder_loop=False,
        speaker_auth=SpeakerAuthenticator(embedder=lambda _b: [1.0, 0.0], threshold=0.6),
    )
    hdr = {"Authorization": "Bearer persist-tok"}
    with TestClient(app1) as c1:
        upd = c1.post(
            "/voice/settings",
            json={
                "fast_tts": True,
                "speak_replies": False,
                "brain_mode": "local",
                "prefer_local_vision": True,
                "local_vlm_model": "qwen2.5vl:3b",
                "tts_voice": "jenny",
            },
            headers=hdr,
        )
        assert upd.status_code == 200
    brain_tele = BradyBrain(
        llm_client=HybridLLMClient(_ScriptedLLM([_FakeResponse(text="Fast reply.")]), mode="cloud"),
        allowed_roots=[tmp_path],
    )
    app2 = create_app(
        brain=brain_tele,
        api_token="persist-tok",
        enable_reminder_loop=False,
        speaker_auth=SpeakerAuthenticator(embedder=lambda _b: [1.0, 0.0], threshold=0.6),
    )
    with TestClient(app2) as c2:
        st2 = c2.get("/voice/status", headers=hdr).json()
        assert st2["fast_tts"] is True
        assert st2["speak_replies"] is False
        assert st2["tts_voice"] == "jenny"
        assert st2["brain_mode"] == "local"
        assert st2["prefer_local_vision"] is True
        assert st2["local_vlm_model"] == "qwen2.5vl:3b"

        # Reset brain_mode to cloud and confirm /chat includes latency_ms & route
        c2.post("/voice/settings", json={"brain_mode": "cloud"}, headers=hdr)
        res = c2.post("/chat", json={"message": "status"}, headers=hdr).json()
        assert res["reply"] == "Fast reply."
        assert isinstance(res["latency_ms"], int) and res["latency_ms"] >= 0
        assert res["route"] == "cloud"

    # 2. UIA navigate_menu_path visual fallback when Electron/custom menu hides element from UIA
    fake_win_backend = SimpleNamespace(
        list_windows=lambda: [
            {"handle": 11, "title": "Premiere Pro", "raw_title": "Premiere Pro", "process_name": "premiere.exe", "pid": 1, "bounds": {}, "is_minimized": False, "is_active": False, "is_sensitive": False},
        ],
        focus_handle=lambda _h: True,
        set_window_state=lambda _h, _a: True,
    )
    uia_only_top = SimpleNamespace(
        inspect_controls=lambda *a, **k: [],
        click_control=lambda h, q, ct=None: {"clicked": q} if q == "View" else (_ for _ in ()).throw(LookupError("not exposed")),
        set_text_control=lambda *a, **k: {},
        read_window_text=lambda *a, **k: "",
    )
    vis_hits: list[str] = []
    utk = UiaToolkit(
        window_toolkit=WindowToolkit(fake_win_backend),
        backend=uia_only_top,
        visual_clicker=lambda target: vis_hits.append(target) or {"clicked": True, "x": 120, "y": 240},
    )
    nav = utk.navigate_menu_path("Premiere", ["View", "Show Audio Waveforms"])
    assert nav["steps_completed"] == 2
    assert nav["details"][0]["method"] == "uia"
    assert nav["details"][1]["method"] == "visual_fallback"
    assert vis_hits == ["Show Audio Waveforms"]

    # 3. Word .docx notes append + extract_document_text round-trip
    ftk = FileToolkit([tmp_path])
    ocr_calls: list[str] = []
    dtk = DocToolkit(ftk, vision_reader=lambda data, mime, prompt: ocr_calls.append(mime) or "Invoice #888 Total $95.00")
    docx_file = tmp_path / "meeting_notes.docx"
    wres = dtk.append_docx_notes(str(docx_file), "Follow-Up Items", ["Send Q4 deck", "Update budget"])
    assert wres["bullets_added"] == 2
    rres = dtk.extract_document_text(str(docx_file))
    assert "Follow-Up Items" in rres["content"] and "Update budget" in rres["content"]

    # Scanned PDF image fallback check via mocked PdfReader page with 0 text + 1 embedded image
    import pypdf

    scanned_pdf = tmp_path / "scanned_invoice.pdf"
    scanned_pdf.write_bytes(b"%PDF-1.4\n%%EOF")

    class _FakePdfReader:
        def __init__(self, _p):
            self.pages = [
                SimpleNamespace(
                    extract_text=lambda: "",
                    images=[SimpleNamespace(name="scan1.png", data=b"\x89PNG\r\n")],
                )
            ]

    orig_reader = pypdf.PdfReader
    pypdf.PdfReader = _FakePdfReader
    try:
        ocr_out = dtk.extract_document_text(str(scanned_pdf))
        assert "Invoice #888" in ocr_out["content"]
        assert ocr_calls == ["image/png"]
    finally:
        pypdf.PdfReader = orig_reader


def test_piper_tts_pyav_video_timestamp_and_gemini_live_session(tmp_path):
    import asyncio
    import av
    from intelligence.gemini_live_voice import GeminiLiveVoiceSession

    # 1. PyAV video creation_time extraction for chronological batch rename
    clips_dir = tmp_path / "clips"
    clips_dir.mkdir()
    vid_path = clips_dir / "clip1.mp4"
    with av.open(str(vid_path), mode="w") as container:
        container.metadata["creation_time"] = "2025-07-04T09:15:30Z"
        stream = container.add_stream("mpeg4", rate=24)
        stream.codec_context.width = 64
        stream.codec_context.height = 64
        frame = av.VideoFrame(64, 64, "yuv420p")
        for pkt in stream.encode(frame):
            container.mux(pkt)
        for pkt in stream.encode():
            container.mux(pkt)

    ftk = FileToolkit([tmp_path])
    vid_plan = ftk.plan_batch_rename(str(clips_dir), label="Shoot", start_index=1)
    assert vid_plan["total_renames"] == 1
    assert os.path.basename(vid_plan["moves"][0]["dst"]).startswith("2025-07-")
    assert os.path.basename(vid_plan["moves"][0]["dst"]).endswith("_Shoot_01.mp4")

    # 2. Local Piper neural TTS model exists on disk and TTSEngine accepts 'piper' provider
    tts_p = TTSEngine(provider="piper")
    assert tts_p.provider == "piper"
    assert TTSEngine._split_tts_chunks("Short check.") == ["Short check."]

    # 3. GeminiLiveVoiceSession handles streaming audio, barge-in interruption, tool calls, and Tier-2 guardrail
    events: list[dict] = []
    audio_out: list[bytes] = []
    cleared = {"count": 0}

    class _FakeSpk:
        def write(self, data: bytes):
            audio_out.append(data)

        def clear(self):
            cleared["count"] += 1

    sent_tool_resps: list = []

    class _FakeLiveSession:
        async def send_tool_response(self, function_responses):
            sent_tool_resps.extend(function_responses)

    brain = BradyBrain(llm_client=_ScriptedLLM([]), allowed_roots=[tmp_path])
    live_sess = GeminiLiveVoiceSession(brain, api_key="test-key", on_event=events.append)
    fake_spk = _FakeSpk()
    tx = {"heard_parts": [], "reply_parts": [], "tool_events": []}

    async def _drive():
        # Tool call (SAFE_READ get_time) + blocked Tier-2 power_action
        await live_sess.handle_server_message(
            _FakeLiveSession(),
            SimpleNamespace(
                server_content=None,
                tool_call=SimpleNamespace(
                    function_calls=[
                        SimpleNamespace(id="id1", name="get_time", args={}),
                        SimpleNamespace(id="id2", name="power_action", args={"action": "lock"}),
                    ]
                ),
            ),
            fake_spk,
            tx,
        )
        # Streaming audio chunk + transcriptions + turn_complete
        await live_sess.handle_server_message(
            _FakeLiveSession(),
            SimpleNamespace(
                tool_call=None,
                server_content=SimpleNamespace(
                    interrupted=False,
                    input_transcription=SimpleNamespace(text="what time is it"),
                    output_transcription=SimpleNamespace(text="It is afternoon."),
                    model_turn=SimpleNamespace(
                        parts=[SimpleNamespace(inline_data=types.Blob(data=b"\x01\x00" * 100, mime_type="audio/pcm"))]
                    ),
                    turn_complete=True,
                ),
            ),
            fake_spk,
            tx,
        )
        # Interruption clears speaker
        await live_sess.handle_server_message(
            _FakeLiveSession(),
            SimpleNamespace(
                tool_call=None,
                server_content=SimpleNamespace(
                    interrupted=True,
                    input_transcription=None,
                    output_transcription=None,
                    model_turn=None,
                    turn_complete=False,
                ),
            ),
            fake_spk,
            tx,
        )

    asyncio.run(_drive())
    assert len(sent_tool_resps) == 2
    assert sent_tool_resps[0].name == "get_time" and sent_tool_resps[0].response["success"] is True
    assert sent_tool_resps[1].name == "power_action" and sent_tool_resps[1].response["approval_required"] is True
    assert len(audio_out) == 1
    assert cleared["count"] == 1
    voice_turns = [ev for ev in events if ev.get("type") == "voice_turn"]
    assert len(voice_turns) == 1
    assert voice_turns[0]["heard"] == "what time is it"
    assert voice_turns[0]["route"] == "gemini_live"


def test_live_voice_does_not_cancel_ui_resolved_or_newer_approval_and_vlm_probe(tmp_path, monkeypatch):
    import threading
    import time
    import intelligence.local_vlm as lv_mod

    # 1. LocalVLMClient.is_available must report available=False when Ollama has no pulled models
    monkeypatch.setattr(
        lv_mod.requests,
        "get",
        lambda url, timeout=None: SimpleNamespace(status_code=200, json=lambda: {"models": []}),
    )
    lv = LocalVLMClient("http://127.0.0.1:11434", model="qwen3-vl:2b")
    empty_probe = lv.is_available()
    assert empty_probe["server_online"] is True
    assert empty_probe["model_installed"] is False
    assert empty_probe["available"] is False

    # 2. Live Mic waiting for confirmation of batch_1 must NOT cancel batch_2 created via UI POST /approvals/tool
    wav = _make_wav()
    first_utterance_sent = threading.Event()
    entered_confirm_wait = threading.Event()
    release_confirm_wait = threading.Event()

    def fake_vad() -> bytes | None:
        if not first_utterance_sent.is_set():
            first_utterance_sent.set()
            return wav
        if not entered_confirm_wait.is_set():
            entered_confirm_wait.set()
            release_confirm_wait.wait(timeout=5.0)
            return None
        time.sleep(0.05)
        return None

    class _DummyTTS:
        voice = "batman"
        preset_name = "batman"
        provider = "edge"
        is_speaking = False
        stopped = False

        def set_voice(self, name):
            return name

        def set_provider(self, prov):
            return prov

        def speak(self, text):
            return True

        def stop(self):
            self.stopped = True

    power_calls: list[str] = []
    auth = SpeakerAuthenticator(embedder=lambda _b: [1.0, 0.0, 0.0, 0.0], threshold=0.6)
    auth.enroll_owner([wav], label="owner", verify_existing=False)
    monkeypatch.setattr(auth, "active_engine_label", lambda: "neural_campplus_512")

    stt = SimpleNamespace(
        ensure_ready_nonblocking=lambda: None,
        transcribe_wav=lambda _b: "organize folder and lock PC",
    )
    llm = HybridLLMClient(
        _ScriptedLLM([
            _FakeResponse(function_calls=[_FakeCall("execute_organize_directory", {"directory": str(tmp_path)})]),
            _FakeResponse(function_calls=[_FakeCall("power_action", {"action": "lock"})]),
            _FakeResponse(text="Locked your PC."),
        ]),
        mode="cloud",
    )
    brain = BradyBrain(
        llm_client=llm,
        allowed_roots=[tmp_path],
        power_runner=lambda action, delay: power_calls.append(action) or {"executed": True},
    )
    brain.computer_toolkit.screen_capturer = lambda: b"\x89PNG\r\n"
    brain.computer_toolkit._analyze_image_bytes = lambda *a, **k: "Desktop visible"
    app = create_app(
        brain=brain,
        api_token="race-tok",
        enable_reminder_loop=False,
        speaker_auth=auth,
        tts_engine=_DummyTTS(),
        local_stt=stt,
        vad_recorder=fake_vad,
    )
    headers = {"Authorization": "Bearer race-tok"}

    with TestClient(app) as client:
        assert client.post("/voice/settings", json={"wake_word_enabled": False}, headers=headers).status_code == 200
        assert client.post("/voice/live/start", headers=headers).status_code == 200
        assert entered_confirm_wait.wait(timeout=5.0)

        # Pending batch #1 is execute_organize_directory
        p1 = client.get("/approvals/pending", headers=headers).json()["pending_approval"]
        assert p1 is not None and p1["tool"] == "execute_organize_directory"

        # User clicks Approve in UI -> resolves batch #1 and creates batch #2 (power_action)
        r1 = client.post("/approvals/tool", json={"approved": True}, headers=headers)
        assert r1.status_code == 200
        assert r1.json()["approval_request"]["tool"] == "power_action"

        # Now release _live_worker's confirmation wait with None (no voice confirmation heard for batch #1)
        release_confirm_wait.set()
        time.sleep(0.15)

        # Batch #2 (power_action) MUST STILL BE PENDING (not cancelled by _live_worker!)
        p2 = client.get("/approvals/pending", headers=headers).json()["pending_approval"]
        assert p2 is not None and p2["tool"] == "power_action"

        # User approves batch #2 -> executes cleanly (not 409 Conflict!)
        r2 = client.post("/approvals/tool", json={"approved": True}, headers=headers)
        assert r2.status_code == 200
        assert r2.json()["reply"] == "Locked your PC."
        assert power_calls == ["lock"]
        assert client.get("/approvals/pending", headers=headers).json()["pending_approval"] is None
        assert client.post("/voice/live/stop", headers=headers).status_code == 200


def test_cloud_fallback_local_tool_filter_and_coordinated_modes(tmp_path):
    from google.genai import errors
    from intelligence.gemini_client import GeminiClient
    from intelligence.local_vlm import _select_relevant_tools
    from tenacity import wait_none

    # 1. GeminiClient falls back automatically from 503/404 primary to healthy secondary model
    seen_models: list[str] = []

    def flaky_models(model, contents, config):
        seen_models.append(model)
        if model == "gemini-3.5-flash-lite":
            raise errors.ServerError(503, {"error": {"code": 503, "message": "Overloaded"}}, None)
        return SimpleNamespace(text="Fallback OK!")

    gc = GeminiClient(
        api_key="test-key",
        model="gemini-3.5-flash-lite",
        fallback_models=("gemini-3.1-flash-lite",),
        max_attempts=1,
        retry_wait=wait_none(),
    )
    gc._client = SimpleNamespace(models=SimpleNamespace(generate_content=flaky_models))
    resp = gc.generate(contents=[])
    assert resp.text == "Fallback OK!"
    assert gc.last_used_model == "gemini-3.1-flash-lite"
    assert seen_models == ["gemini-3.5-flash-lite", "gemini-3.1-flash-lite"]

    # 2. Local tool filtering trims 20+ schemas to <=8 relevant tools and preserves multi-turn tool calls
    fake_tools = [
        {"type": "function", "function": {"name": n, "description": d, "parameters": {"type": "object", "properties": {}}}}
        for n, d in [
            ("get_time", "Get current time"),
            ("open_application", "Launch desktop app"),
            ("tile_windows", "Tile windows side by side"),
            ("extract_document_text", "Read PDF and Excel docs"),
            ("search_web", "Search the web"),
            ("manage_reminder", "Create reminders"),
            ("capture_photo", "Take webcam photo"),
            ("read_clipboard", "Read clipboard text"),
            ("append_excel_rows", "Append Excel rows"),
            ("plan_batch_rename", "Rename files chronologically"),
        ]
    ]
    picked_time = _select_relevant_tools(fake_tools, [{"role": "user", "content": "what time is it?"}], max_tools=5)
    assert picked_time and picked_time[0]["function"]["name"] == "get_time"
    assert len(picked_time) <= 5
    assert _select_relevant_tools(fake_tools, [{"role": "user", "content": "hello"}], max_tools=5) == []

    msgs = LocalVLMClient._contents_to_messages([
        types.Content(role="model", parts=[types.Part.from_function_call(name="get_time", args={})]),
        types.Content(role="user", parts=[types.Part.from_function_response(name="get_time", response={"result": "10:00 PM"})]),
    ])
    assert msgs[0]["tool_calls"][0]["function"]["name"] == "get_time"
    assert msgs[1]["role"] == "tool" and msgs[1]["tool_name"] == "get_time"

    # 3. Switching brain_mode='local' enforces offline defaults & blocks gemini_live; /network/info exposes LAN URLs
    brain = BradyBrain(
        llm_client=HybridLLMClient(_ScriptedLLM([]), mode="cloud"),
        allowed_roots=[tmp_path],
    )
    app = create_app(
        brain=brain,
        api_token="mode-tok",
        enable_reminder_loop=False,
        speaker_auth=SpeakerAuthenticator(embedder=lambda _b: [1.0, 0.0], threshold=0.6),
    )
    hdr = {"Authorization": "Bearer mode-tok"}
    with TestClient(app) as client:
        res_local = client.post("/voice/settings", json={"brain_mode": "local"}, headers=hdr)
        assert res_local.status_code == 200
        body = res_local.json()
        assert body["brain_mode"] == "local"
        assert body["prefer_local_vision"] is True
        assert body["fast_tts"] is True
        assert body["live_engine"] == "whisper"

        # gemini_live rejected cleanly in 100% local offline mode
        bad = client.post("/voice/settings", json={"live_engine": "gemini_live"}, headers=hdr)
        assert bad.status_code == 400

        net = client.get("/network/info", headers=hdr)
        assert net.status_code == 200
        assert "lan_urls" in net.json() and "firewall_rule_cmd" in net.json()


def test_phase2_batman_dsp_drain_confirm_brave_and_vlm_recovery(tmp_path, monkeypatch):
    from pathlib import Path
    import numpy as np
    from intelligence import tts as tts_mod
    from intelligence import voice as voice_mod
    from intelligence.local_vlm import LocalVLMClient
    from tools.file_tools import _is_protected_os_write_dir
    from tools.system_tools import SystemToolkit

    # 1. Piper streaming applies Batman DSP when dsp_effect="batman"
    dsp_called = {"count": 0}
    written_bytes: list[bytes] = []

    class _FakeChunk:
        sample_rate = 22050
        sample_channels = 1
        audio_int16_bytes = (np.sin(np.linspace(0, 20, 4410)) * 8000).astype(np.int16).tobytes()

    class _FakePiperVoice:
        def synthesize(self, _text):
            yield _FakeChunk()

    class _FakeOutStream:
        def __init__(self, **_kw):
            pass

        def start(self):
            pass

        def write(self, data):
            written_bytes.append(data)

        def stop(self):
            pass

        def close(self):
            pass

    orig_dsp = tts_mod._apply_voice_dsp

    def _spy_dsp(samples, sr, effect="batman"):
        dsp_called["count"] += 1
        return orig_dsp(samples, sr, effect)

    monkeypatch.setattr(tts_mod, "_load_piper_voice", lambda _name="": _FakePiperVoice())
    monkeypatch.setattr(tts_mod, "_apply_voice_dsp", _spy_dsp)
    import sounddevice as sd

    monkeypatch.setattr(sd, "RawOutputStream", _FakeOutStream)
    assert tts_mod._speak_piper_streaming("I am Brady.", dsp_effect="batman") is True
    assert dsp_called["count"] == 1
    assert written_bytes and len(written_bytes[0]) > 4410 * 2  # pitch deepened strongly (0.80x)
    # Verify all stylized cartoon presets produce valid finite audio
    test_sig = np.sin(np.linspace(0, 60, 4410)).astype(np.float32) * 0.4
    for preset_name, cfg in tts_mod.VOICE_PROFILES.items():
        if cfg.get("dsp"):
            eff_out = orig_dsp(test_sig, 22050, cfg["dsp"])
            assert eff_out.size >= 16 and np.all(np.isfinite(eff_out)), preset_name

    # 2. _drain_stream discards buffered stale PCM frames
    class _FakeStream:
        def __init__(self):
            self.read_available = 960
            self.reads = 0

        def read(self, n):
            self.reads += 1
            take = min(n, self.read_available)
            self.read_available -= take
            return (b"\x00" * take * 2, False)

    fake_stream = _FakeStream()
    voice_mod._drain_stream(fake_stream, 480)
    assert fake_stream.read_available == 0 and fake_stream.reads >= 1

    # 3. SpeakerAuth threshold_override allows short follow-up confirmations while keeping strict power_action
    emb_map = {b"owner": [1.0, 0.0], b"short": [0.28, 0.96], b"noise": [0.10, 0.99]}
    auth = SpeakerAuthenticator(embedder=lambda b: emb_map.get(b, [0.0, 1.0]), threshold=0.36)
    auth.enroll_owner([b"owner"], label="owner", verify_existing=False)
    assert auth.verify_speaker(b"short").verified is False
    assert auth.verify_speaker(b"short", threshold_override=0.26).verified is True
    assert auth.verify_speaker(b"noise", threshold_override=0.26).verified is False

    va = voice_mod.VoiceAssistant(
        BradyBrain(llm_client=_ScriptedLLM([]), allowed_roots=[tmp_path]),
        speaker_auth=auth,
    )
    assert va._confirmation_threshold("power_action", "shutdown") is None
    assert va._confirmation_threshold("execute_organize_directory", None) is not None

    # 4. cancel_pending_tool(context_note=...) preserves user turn + model note
    brain = BradyBrain(llm_client=_ScriptedLLM([
        _FakeResponse(function_calls=[_FakeCall("execute_organize_directory", {"directory": str(tmp_path)})]),
    ]), allowed_roots=[tmp_path])
    paused = brain.chat("Organize my folder")
    assert paused.approval_request is not None
    brain.cancel_pending_tool(context_note="Cancelled execute_organize_directory waiting for confirmation.")
    contents = brain.engine.conversation.get_contents()
    assert len(contents) == 2
    assert contents[0].role == "user" and contents[1].role == "model"
    assert "execute_organize_directory" in contents[1].parts[0].text

    # 5. open_url_in_browser + brave alias + URL redirect in open_application + SSRF block
    launched: list[list[str]] = []
    sys_tk = SystemToolkit(
        brain.file_toolkit,
        launcher=lambda cmd: launched.append(cmd) or 123,
        url_validator=lambda u: u if u.startswith("https://") and "127.0.0.1" not in u else (_ for _ in ()).throw(PermissionError("Blocked")),
    )
    res_url = sys_tk.open_url_in_browser("gmail", browser="brave")
    assert res_url["launched"] is True and res_url["url"] == "https://mail.google.com"
    assert "brave" in launched[-1][0].lower() and launched[-1][1] == "https://mail.google.com"

    res_redir = sys_tk.open_application("brave", target_path="https://www.youtube.com")
    assert res_redir["browser"] == "brave" and res_redir["url"] == "https://www.youtube.com"
    with pytest.raises(PermissionError):
        sys_tk.open_url_in_browser("file:///C:/Windows/win.ini", browser="brave")

    # 6. Risk tiers: analyze_screen SAFE_READ, browser_navigate & open_url_in_browser REVERSIBLE_WRITE
    assert brain.registry.get("analyze_screen").risk_tier == "SAFE_READ"
    assert brain.registry.get("browser_navigate").risk_tier == "REVERSIBLE_WRITE"
    assert brain.registry.get("open_url_in_browser").risk_tier == "REVERSIBLE_WRITE"
    assert _is_protected_os_write_dir(Path(r"C:\Windows\System32")) is True
    assert _is_protected_os_write_dir(Path(r"C:\\")) is True
    assert _is_protected_os_write_dir(tmp_path) is False

    # 7. LocalVLMClient omits think=False for images and recovers from HTTP 400 non-vision model
    seen_payloads: list[dict] = []

    class _FakeResp:
        def __init__(self, code, data):
            self.status_code = code
            self._data = data

        def json(self):
            return self._data

        def raise_for_status(self):
            if self.status_code >= 400:
                raise RuntimeError(f"HTTP {self.status_code}")

    def _fake_post(url, json=None, timeout=None):
        seen_payloads.append(dict(json or {}))
        if json["model"] == "qwen2.5:1.5b":
            return _FakeResp(400, {"error": "does not support multimodal"})
        return _FakeResp(200, {"message": {"role": "assistant", "content": "Blue screen"}})

    def _fake_get(url, timeout=None):
        return _FakeResp(200, {"models": [{"name": "qwen2.5:1.5b"}, {"name": "qwen3-vl:2b"}]})

    import requests as req_mod

    monkeypatch.setattr(req_mod, "post", _fake_post)
    monkeypatch.setattr(req_mod, "get", _fake_get)
    vlm = LocalVLMClient(model="qwen2.5:1.5b")
    out = vlm.generate([
        types.Content(role="user", parts=[
            types.Part.from_text(text="Describe"),
            types.Part.from_bytes(data=b"\x89PNG\r\n", mime_type="image/png"),
        ])
    ])
    assert out.text == "Blue screen"
    assert len(seen_payloads) == 2
    assert seen_payloads[1]["model"] == "qwen3-vl:2b"
    assert "think" not in seen_payloads[1]


def test_phase3_fast_browser_route_click_upgrades_and_hybrid_vision_reset(tmp_path, monkeypatch):
    from tools.computer_tools import _parse_json_object
    from tools.uia_tools import _clean_ui_query
    from tools.system_tools import SystemToolkit

    # 1. FastLocalRouter handles "go to Brave browser and open my Gmail" in 0 LLM calls (works in local mode!)
    launched: list[list[str]] = []
    llm_calls = {"n": 0}

    class _CountingLLM:
        mode = "local"
        prefer_local_vision = True

        def generate(self, *a, **k):
            llm_calls["n"] += 1
            raise AssertionError("Should have fast-routed without calling LLM!")

    brain = BradyBrain(
        llm_client=_CountingLLM(),
        allowed_roots=[tmp_path],
        app_launcher=lambda cmd: launched.append(cmd) or 777,
    )
    brain.system_toolkit.url_validator = lambda u: u

    router = FastLocalRouter(brain)
    r1 = router.try_execute("Brady, I want you to go to Brave browser and open my Gmail.")
    assert r1 is not None and r1.tool_events[0]["tool"] == "open_url_in_browser"
    assert "brave" in launched[-1][0].lower() and launched[-1][1] == "https://mail.google.com"

    r2 = router.try_execute("open YouTube in Chrome")
    assert r2 is not None and launched[-1][1] == "https://www.youtube.com"

    # Chained request still falls through to planner LLM
    assert router.try_execute("open Gmail in Brave and read the first email") is None
    assert llm_calls["n"] == 0

    # 2. _parse_json_object strips <think> blocks and picks the final grounding JSON object
    parsed = _parse_json_object(
        '<think>Looking at {"note": "ignore me"}</think>\n'
        '{"found": true, "element_label": "Kotak Bank", "x_px": 540, "y_px": 379}'
    )
    assert parsed["found"] is True and parsed["x_px"] == 540 and parsed["y_px"] == 379

    # 3. _clean_ui_query unwraps verbose quoted labels from audit_logs #561/#564
    assert _clean_ui_query("the email subject line 'Alert: UPI debit transaction successful'") == (
        "Alert: UPI debit transaction successful"
    )
    assert _clean_ui_query("the text 'Kotak Bank 2'") == "Kotak Bank 2"

    # 4. Switching brain_mode='hybrid' resets prefer_local_vision=False so screenshots stay fast on Gemini
    hybrid_llm = HybridLLMClient(_ScriptedLLM([]), mode="local", prefer_local_vision=True)
    b2 = BradyBrain(llm_client=hybrid_llm, allowed_roots=[tmp_path])
    app = create_app(
        brain=b2,
        api_token="p3-tok",
        enable_reminder_loop=False,
        speaker_auth=SpeakerAuthenticator(embedder=lambda _b: [1.0, 0.0], threshold=0.6),
    )
    with TestClient(app) as client:
        res = client.post("/voice/settings", json={"brain_mode": "hybrid"}, headers={"Authorization": "Bearer p3-tok"})
        assert res.status_code == 200
        assert res.json()["brain_mode"] == "hybrid"
        assert res.json()["prefer_local_vision"] is False


def test_stop_live_phrases_and_mute_stop_listening(tmp_path):
    from tools.system_tools import SystemToolkit

    for phrase in (
        "Finish, stop listening, live.",
        "I'm watching a movie, so don't listen.",
        "stop live",
        "please stop live mode",
        "do not listen",
    ):
        intent = classify_local_voice_intent(phrase, require_wake_word=False)
        assert intent["handled_locally"] is True and intent["action"] == "stop_assistant", phrase

    # Ambient unrelated phrase still passes through
    assert classify_local_voice_intent("turn off the kitchen lights", require_wake_word=False)["handled_locally"] is False

    # assistant_control("mute") must stop live listening too (audit messages #269-270)
    brain = BradyBrain(llm_client=_ScriptedLLM([]), allowed_roots=[tmp_path])
    sys_tk = SystemToolkit(brain.file_toolkit)
    assert sys_tk.assistant_control("mute")["stop_listening"] is True


def test_natural_stop_vocative_wake_hallucination_and_gemini_live_stop(tmp_path):
    import asyncio
    from intelligence.gemini_live_voice import GeminiLiveVoiceSession
    from intelligence.voice import extract_flexible_wake_command

    # 1. Natural stop phrases including real failing DB utterance "You can stop here Brady."
    for phrase in (
        "You can stop here Brady.",
        "Brady shutdown",
        "brady stop",
        "stop",
        "shutdown",
        "shut down",
        "brady, please stop the mic",
        "shut it down, brady",
        "ok stop now brady",
        "brady go to sleep",
        "mute mic",
    ):
        intent = classify_local_voice_intent(phrase, require_wake_word=True)
        assert intent["handled_locally"] is True and intent["action"] == "stop_assistant", phrase

    # 2. Must NOT falsely stop on media/ambient/PC-power phrases
    for non_stop in (
        "Hey, ready shut down",
        "now I will stop the video",
        "please shut down the stream",
        "brady, pause the video",
        "brady, stop the music",
        "turn off the kitchen lights",
        "Hey Brady shut down my PC",
    ):
        intent = classify_local_voice_intent(non_stop, require_wake_word=False)
        assert intent["action"] != "stop_assistant", non_stop

    # 3. Flexible wake-word detection (leading fillers, trailing vocative, reject prepositions)
    assert extract_flexible_wake_command("Wait, Brady open Chrome") == (True, "open Chrome")
    assert extract_flexible_wake_command("Click on Send, Brady.") == (True, "Click on Send")
    assert extract_flexible_wake_command("Click on Send the Brady.") == (True, "Click on Send")
    assert extract_flexible_wake_command("We were talking about Brady")[0] is False
    assert extract_flexible_wake_command("Hey, ready shut down")[0] is False

    # 4. Background Whisper hallucinations silently ignored in live mode
    wav = _make_wav()
    brain = BradyBrain(llm_client=_ScriptedLLM([]), allowed_roots=[tmp_path])
    for junk in ("subscribe", "okay", "yeah", "music", "a"):
        va = VoiceAssistant(
            brain,
            speaker=lambda _t: True,
            local_stt=SimpleNamespace(transcribe_wav=lambda _b, j=junk: j),
            wake_word_enabled=False,
        )
        res = va.handle_voice_bytes(wav, "audio/wav", speak_reply=False, suppress_low_similarity_noise=True)
        assert res.spoken_text == "" and res.turn.reply == "", junk

    # 5. GeminiLiveVoiceSession enforces wake rule in system instruction and stops on tool/transcript
    events: list[dict] = []
    cleared = {"n": 0}
    fake_spk = SimpleNamespace(write=lambda _b: None, clear=lambda: cleared.__setitem__("n", cleared["n"] + 1))

    class _FakeLive:
        async def send_tool_response(self, function_responses):
            return None

    sess = GeminiLiveVoiceSession(brain, api_key="k", on_event=events.append, wake_word_enabled=True)
    cfg = sess._build_config()
    assert "LIVE VOICE WAKE RULE" in str(cfg.system_instruction)

    tx = {"heard_parts": [], "reply_parts": [], "tool_events": []}
    asyncio.run(
        sess.handle_server_message(
            _FakeLive(),
            SimpleNamespace(
                server_content=SimpleNamespace(
                    interrupted=False,
                    input_transcription=SimpleNamespace(text="Brady shutdown"),
                    output_transcription=None,
                    model_turn=None,
                    turn_complete=False,
                ),
                tool_call=None,
            ),
            fake_spk,
            tx,
        )
    )
    assert sess._stop_event.is_set() is True
    assert cleared["n"] == 1
    assert any(ev.get("live_running") is False for ev in events)

    # Also stops on assistant_control tool call
    sess2 = GeminiLiveVoiceSession(brain, api_key="k", on_event=events.append, wake_word_enabled=False)
    tx2 = {"heard_parts": [], "reply_parts": [], "tool_events": []}
    asyncio.run(
        sess2.handle_server_message(
            _FakeLive(),
            SimpleNamespace(
                server_content=None,
                tool_call=SimpleNamespace(
                    function_calls=[SimpleNamespace(id="s1", name="assistant_control", args={"action": "stop"})]
                ),
            ),
            fake_spk,
            tx2,
        )
    )
    assert sess2._stop_event.is_set() is True


def test_live_voice_refuses_overlapping_worker_and_local_mode_persists(tmp_path):
    import threading
    import time

    release_old = threading.Event()
    entered_count = {"n": 0}

    def blocking_vad():
        entered_count["n"] += 1
        if entered_count["n"] == 1:
            release_old.wait(timeout=30.0)
        else:
            time.sleep(0.05)
        return None

    class _DummyTTS:
        provider = "edge"
        preset_name = "batman"
        voice = "batman"
        is_speaking = False

        def speak(self, _text):
            return True

        def stop(self):
            return None

    wav = _make_wav()
    llm = HybridLLMClient(_ScriptedLLM([]), mode="hybrid")
    brain = BradyBrain(llm_client=llm, allowed_roots=[tmp_path])
    app = create_app(
        brain=brain,
        api_token="overlap-token",
        enable_reminder_loop=False,
        tts_engine=_DummyTTS(),
        local_stt=SimpleNamespace(transcribe_wav=lambda _b: ""),
        vad_recorder=blocking_vad,
        mic_recorder=lambda duration_seconds=3.5: wav,
    )
    headers = {"Authorization": "Bearer overlap-token"}

    with TestClient(app) as client:
        # 1. Start live worker #1 (blocks inside vad_recorder)
        r1 = client.post("/voice/live/start", headers=headers)
        assert r1.status_code == 200
        assert r1.json()["live_running"] is True
        for _ in range(50):
            if entered_count["n"] >= 1:
                break
            time.sleep(0.02)
        assert entered_count["n"] == 1

        # 2. Simulate stop setting live_running=False while worker #1 is still unwinding
        stop_resp = client.post("/voice/live/stop", headers=headers)
        assert stop_resp.status_code == 200
        assert stop_resp.json()["live_running"] is False

        # 3. Attempting start while worker #1 is still alive must NOT spawn a 2nd overlapping thread
        r2 = client.post("/voice/live/start", headers=headers)
        assert r2.status_code == 200
        assert r2.json()["live_running"] is False
        assert "still stopping" in r2.json()["last_status"].lower()
        assert entered_count["n"] == 1

        # 4. Once worker #1 exits, restarting succeeds normally
        release_old.set()
        time.sleep(0.2)
        r3 = client.post("/voice/live/start", headers=headers)
        assert r3.status_code == 200
        assert r3.json()["live_running"] is True
        r4 = client.post("/voice/live/stop", headers=headers)
        assert r4.status_code == 200
        assert r4.json()["live_running"] is False

        # 5. Switching brain_mode to "local" updates API response and live HybridLLMClient
        mode_resp = client.post("/voice/settings", json={"brain_mode": "local"}, headers=headers)
        assert mode_resp.status_code == 200
        assert mode_resp.json()["brain_mode"] == "local"
        assert llm.mode == "local"
        assert client.get("/voice/status", headers=headers).json()["brain_mode"] == "local"
