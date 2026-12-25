"""Regression tests for full-codebase audit fixes and Phase 2 Skydive real-time core."""

from __future__ import annotations

from io import BytesIO
import logging
from pathlib import Path
from types import SimpleNamespace

from fastapi.testclient import TestClient
from google.genai import types
from PIL import Image
import pytest

from agent.brain import BradyBrain
from config.runtime_prefs import save_runtime_prefs, load_runtime_prefs
from config.settings import settings
from core.safety import is_sensitive_window_title, redact_secrets
from core.ux_narrator import narrate_tool_done
from intelligence.frame_stream import DesktopFrameStream, TemporalStateLedger
from intelligence.gemini_live_voice import _LIVE_STREAM_STOP_RE
from intelligence.speculative_router import SpeculativePreExecutor
from intelligence.voice import classify_active_task_voice_command
from interfaces.api.app import _TokenRedactingLogFilter, create_app
from personalization.pending_preference_manager import create_pending_preference, resolve_pending_preference
from tools.browser_tools import _is_forbidden_ip, validate_public_url
from tools.computer_tools import ComputerToolkit, annotate_som_badges
from tools.doc_tools import DocToolkit
from tools.file_tools import FileToolkit, _is_protected_os_write_dir
from tools.live_browser import LiveBrowserSession
from tools.system_tools import SystemToolkit
from tools.web_digest import summarize_browser_to_docx


def test_security_audit_fixes(tmp_path, monkeypatch):
    # 1. websocket-client installed & importable
    import websocket
    assert websocket is not None

    # 2. Canonical privacy regex blocks 2FA/Authenticator/Bank/Vault without false positives
    assert is_sensitive_window_title("Google Authenticator - 2FA") is not None
    assert is_sensitive_window_title("Chase Bank - Online") is not None
    assert is_sensitive_window_title("Memory Bank Notes") is None
    assert is_sensitive_window_title("Power Bank Review") is None

    # 3. redact_secrets masks settings.api_token
    if settings.api_token and len(settings.api_token) >= 8:
        assert settings.api_token not in redact_secrets(f"tok={settings.api_token}")

    # 4. SSRF blocks Tailscale/CGNAT range 100.64.0.0/10
    assert _is_forbidden_ip("100.64.0.1") is True
    assert _is_forbidden_ip("100.100.100.200") is True
    assert _is_forbidden_ip("93.184.216.34") is False

    # 5. web_digest NEVER swallows SSRF PermissionError into screenshot OCR
    ocr_called = {"flag": False}
    ctk = ComputerToolkit(FileToolkit([tmp_path]), llm_client=SimpleNamespace(generate=lambda **k: None))
    ctk.analyze_screen = lambda **k: ocr_called.__setitem__("flag", True) or {"analysis": "secret"}
    with pytest.raises(PermissionError):
        summarize_browser_to_docx(
            file_toolkit=FileToolkit([tmp_path]),
            computer_toolkit=ctk,
            url="http://127.0.0.1:8765/memories",
        )
    assert ocr_called["flag"] is False
    # Public analyze_image_bytes exists on ComputerToolkit
    assert callable(ctk.analyze_image_bytes)

    # 6. live_browser redacts & quarantines interactive_elements
    drv = SimpleNamespace(
        goto=lambda u: {"url": u, "title": "t"},
        click=lambda s: {},
        fill=lambda *a, **k: {},
        press_key=lambda k: {},
        get_page_snapshot=lambda: {
            "url": "https://example.com",
            "title": "Test",
            "text": "Normal text",
            "interactive_elements": ['[1] input#tok "sk-abcdefghijklmnopqrstuvwxyz123456"'],
        },
        close=lambda: None,
    )
    snap = LiveBrowserSession(driver=drv).read_page()
    assert "sk-abcdefghijklmnopqrstuvwxyz123456" not in snap["interactive_elements"]
    assert "[UNTRUSTED EXTERNAL WEB CONTENT" in snap["interactive_elements"]

    # 7. system_tools blocks LOLBins and path separators
    stk = SystemToolkit(FileToolkit([tmp_path]))
    for bad in ("cmd", "rundll32", "mshta", r"C:\Windows\System32\cmd.exe"):
        with pytest.raises(PermissionError):
            stk.open_application(bad)

    # 8. file_tools blocks \\?\C:\Windows extended prefix
    assert _is_protected_os_write_dir(Path(r"\\?\C:\Windows")) is True
    assert _is_protected_os_write_dir(Path(r"\\?\C:\Windows\System32")) is True

    # 9. runtime_prefs preserves widget_reminders_orb_hidden
    saved = save_runtime_prefs({"widget_reminders_orb_hidden": True})
    assert saved.get("widget_reminders_orb_hidden") is True
    assert load_runtime_prefs().get("widget_reminders_orb_hidden") is True

    # 10. Log filter redacts ticket= too
    flt = _TokenRedactingLogFilter()
    rec = logging.LogRecord("test", logging.INFO, "", 0, "GET /ws/chat?ticket=abc123SECRET&foo=1", (), None)
    flt.filter(rec)
    assert "abc123SECRET" not in rec.msg
    assert "ticket=[REDACTED]" in rec.msg

    # 11. DocToolkit rejects headerless multi-letter names like SKU/QTY/TAX as Excel column letters
    dtk = DocToolkit(FileToolkit([tmp_path]))
    xlsx = tmp_path / "bad_col.xlsx"
    dtk.append_excel_rows(str(xlsx), [["a", "b"]])
    with pytest.raises(ValueError):
        dtk.write_excel_cells(str(xlsx), [{"row": 2, "column": "SKU", "value": "X"}])


def test_narrator_voice_guards_and_approved_pref_dedup():
    # Nested interrupted result renders stopped instead of done
    info = narrate_tool_done("gui_drag", {}, {"success": True, "result": {"interrupted": True}})
    assert info["status"] == "stopped"

    # Gemini Live stop regex ignores questions / media commands
    assert _LIVE_STREAM_STOP_RE.search("how do I mute mic") is None
    assert _LIVE_STREAM_STOP_RE.search("stop listening to Spotify") is None
    assert _LIVE_STREAM_STOP_RE.search("Hey Brady, stop listening") is not None

    # 'wait a second' must NOT interrupt active task
    assert classify_active_task_voice_command("wait a second")["action"] == "ignore"

    # Approved preference is never re-proposed endlessly
    c1 = create_pending_preference("Prefers dark mode", "ui_theme", "dark_mode_eval", 3)
    assert c1["status"] == "success"
    resolve_pending_preference(c1["pending_id"], "yes")
    c2 = create_pending_preference("Prefers dark mode", "ui_theme", "dark_mode_eval", 5)
    assert c2["status"] == "already_approved"


def test_phase2_frame_stream_speculative_som_and_steering(tmp_path):
    # 1. TemporalStateLedger & change gating
    ledger = TemporalStateLedger(max_entries=5)
    ledger.record("VS Code", 3.2, hidden_private_windows=1)
    assert "VS Code" in ledger.summary_text()
    assert "1 private hidden" in ledger.summary_text()

    fs = DesktopFrameStream(diff_threshold_pct=1.5, heartbeat_seconds=8.0)
    assert fs.should_emit_frame(prev_title="A", cur_title="B", diff_pct=0.0, seconds_since_emit=0.1) is True
    assert fs.should_emit_frame(prev_title="A", cur_title="A", diff_pct=2.0, seconds_since_emit=0.1) is True
    assert fs.should_emit_frame(prev_title="A", cur_title="A", diff_pct=0.1, seconds_since_emit=1.0) is False
    assert fs.should_emit_frame(prev_title="A", cur_title="A", diff_pct=0.1, seconds_since_emit=9.0) is True

    # 2. SpeculativePreExecutor fires safe app once per turn, rejects unsafe commands
    launched: list[str] = []
    spec = SpeculativePreExecutor(launcher=launched.append)
    assert spec.on_partial_transcript("delete my files") is None
    assert spec.on_partial_transcript("hey brady open brave") == "brave"
    assert spec.on_partial_transcript("hey brady open brave and check mail") is None  # deduped!
    spec.reset_turn()
    assert spec.on_partial_transcript("focus vscode") == "vscode"

    # 3. Set-of-Mark (SoM) 1-call badge selection
    buf = BytesIO()
    Image.new("RGB", (640, 360), (20, 20, 30)).save(buf, format="PNG")
    png_bytes = buf.getvalue()
    som_img, badge_map = annotate_som_badges(
        Image.open(BytesIO(png_bytes)),
        [{"name": "Inbox", "center_x": 120, "center_y": 80}],
        640,
        360,
    )
    assert 1 in badge_map and som_img.size == (640, 360)

    clicks: list[tuple[int, int, str]] = []
    gui = SimpleNamespace(click_at=lambda x, y, button="tap": clicks.append((x, y, button)) or {"clicked": True})
    llm = SimpleNamespace(
        generate=lambda **k: SimpleNamespace(text='{"found": true, "id": 1, "reason": "Inbox tab"}'),
        vision_generate=lambda **k: SimpleNamespace(text='{"found": true, "id": 1, "reason": "Inbox tab"}'),
    )
    ctk = ComputerToolkit(
        FileToolkit([tmp_path]),
        llm_client=llm,
        window_title_getter=lambda: "Brave",
        screen_capturer=lambda: png_bytes,
        gui_toolkit=gui,
    )
    som_res = ctk.visual_click_som("Inbox", [{"name": "Inbox", "center_x": 120, "center_y": 80}])
    assert som_res is not None and som_res["method"] == "som_badge" and clicks == [(120, 80, "tap")]

    # 4. API: /chat/steer, /pairing/qr_payload, /vision/ledger, stale approval_id 409, atomic settings validation
    seen_contents: list = []

    class _FakeLLM:
        mode = "cloud"
        last_route = "cloud"

        def __init__(self):
            self.step = 0

        def set_mode(self, m):
            self.mode = m

        def generate(self, contents, system_instruction="", tools=None, model=None):
            seen_contents.append(list(contents))
            self.step += 1
            if self.step == 1:
                call = SimpleNamespace(name="power_action", args={"action": "lock"})
                return SimpleNamespace(
                    text="",
                    function_calls=[call],
                    candidates=[SimpleNamespace(content=types.Content(role="model", parts=[types.Part.from_function_call(name="power_action", args={"action": "lock"})]))],
                )
            return SimpleNamespace(text="Steered done.", function_calls=[], candidates=[])

    brain = BradyBrain(llm_client=_FakeLLM(), allowed_roots=[tmp_path])
    app = create_app(brain=brain, api_token="p2-tok", enable_reminder_loop=False)
    headers = {"Authorization": "Bearer p2-tok"}

    with TestClient(app) as client:
        # Invalid brain_mode or local+gemini_live rejected WITHOUT mutating mode
        assert client.post("/voice/settings", json={"brain_mode": "invalid"}, headers=headers).status_code == 400
        assert client.post("/voice/settings", json={"brain_mode": "local", "live_engine": "gemini_live"}, headers=headers).status_code == 400
        assert brain.llm.mode == "cloud"

        # QR pairing payload + vision ledger
        qr = client.get("/pairing/qr_payload", headers=headers)
        assert qr.status_code == 200 and qr.json()["api_token"] == "p2-tok"
        led = client.get("/vision/ledger", headers=headers)
        assert led.status_code == 200 and "entries" in led.json()

        # Trigger pending approval & reject stale approval_id with 409
        t1 = client.post("/chat", json={"message": "lock pc"}, headers=headers).json()
        assert t1["approval_request"]["tool"] == "power_action"
        stale = client.post("/approvals/tool", json={"approved": True, "approval_id": "stale_wrong"}, headers=headers)
        assert stale.status_code == 409

        # Live steer queued & injected on next round
        steer = client.post("/chat/steer", json={"instruction": "actually just summarize instead"}, headers=headers)
        assert steer.status_code == 200 and steer.json()["queued"] is True
        res = client.post("/approvals/tool", json={"approved": False}, headers=headers)
        assert res.status_code == 200
        assert any("LIVE USER STEERING" in str(c) for c in seen_contents[-1])
