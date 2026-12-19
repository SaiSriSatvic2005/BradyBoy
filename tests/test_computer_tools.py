from types import SimpleNamespace
import pytest
from google.genai import types

from agent.brain import BradyBrain
from memory.repositories import SessionRepository
from tools.computer_tools import ComputerToolkit
from tools.file_tools import FileToolkit


class FakeCall:
    def __init__(self, name: str, args: dict):
        self.name = name
        self.args = args


class FakeResponse:
    def __init__(self, text: str | None = None, function_calls=None):
        self.text = text
        self.function_calls = function_calls or []
        parts = [types.Part.from_text(text=text)] if text else []
        self.candidates = [
            SimpleNamespace(content=types.Content(role="model", parts=parts))
        ]


class FakeVisionLLM:
    def __init__(self, responses):
        self._responses = list(responses)
        self.seen_parts = []

    def generate(self, contents, system_instruction="", tools=None, model=None):
        if contents and contents[-1].parts:
            self.seen_parts.append(contents[-1].parts)
        return self._responses.pop(0)


def test_privacy_blocklist_prevents_screen_capture_on_sensitive_windows(tmp_path):
    captured = {"called": False}

    def fake_capture():
        captured["called"] = True
        return b"png-bytes"

    toolkit = ComputerToolkit(
        file_toolkit=FileToolkit([tmp_path]),
        llm_client=FakeVisionLLM([]),
        window_title_getter=lambda: "Bitwarden Password Manager - Chrome",
        screen_capturer=fake_capture,
    )

    with pytest.raises(PermissionError, match="privacy"):
        toolkit.analyze_screen("What is on my screen?")

    assert captured["called"] is False


def test_analyze_screen_runs_without_approval_and_redacts_secrets(tmp_path):
    llm = FakeVisionLLM([
        FakeResponse(function_calls=[FakeCall("analyze_screen", {"question": "What error is shown?"})]),
        # This second call comes from ComputerToolkit._analyze_image_bytes
        FakeResponse(text='Terminal shows ImportError and GEMINI_API_KEY="AIzaSyLEAKED12345678901234"'),
        # Final AgentEngine reply after observing tool output
        FakeResponse(text="Your terminal shows an ImportError."),
    ])

    file_tk = FileToolkit([tmp_path])
    comp_tk = ComputerToolkit(
        file_toolkit=file_tk,
        llm_client=llm,
        window_title_getter=lambda: "Visual Studio Code - Brady",
        screen_capturer=lambda: b"\x89PNG\r\n\x1a\nfake",
    )

    brain = BradyBrain(llm_client=llm, allowed_roots=[tmp_path], computer_toolkit=comp_tk)
    done = brain.chat("What is on my screen?")
    assert done.approval_request is None
    assert "ImportError" in done.reply
    tool_output = done.tool_events[-1]["result"]["result"]
    assert "AIzaSyLEAKED" not in tool_output["analysis"]
    assert "[REDACTED_SECRET]" in tool_output["analysis"]


def test_analyze_image_file_respects_path_jail_and_extension_checks(tmp_path):
    allowed = tmp_path / "imgs"
    allowed.mkdir()
    outside = tmp_path / "outside.png"
    outside.write_bytes(b"png")

    good_img = allowed / "ui.png"
    good_img.write_bytes(b"png-data")
    bad_ext = allowed / "notes.txt"
    bad_ext.write_text("hi", encoding="utf-8")

    llm = FakeVisionLLM([FakeResponse(text="A clean Flutter chat screen.")])
    toolkit = ComputerToolkit(FileToolkit([allowed]), llm)

    with pytest.raises(PermissionError, match="outside permitted"):
        toolkit.analyze_image_file(str(outside))

    with pytest.raises(ValueError, match="Unsupported image"):
        toolkit.analyze_image_file(str(bad_ext))

    res = toolkit.analyze_image_file(str(good_img), "What UI is this?")
    assert res["analysis"] == "A clean Flutter chat screen."


def test_chat_with_media_attaches_bytes_and_logs_text_marker(tmp_path):
    llm = FakeVisionLLM([FakeResponse(text="I see a traceback in main.py.")])
    brain = BradyBrain(llm_client=llm, allowed_roots=[tmp_path])

    turn = brain.chat_with_media("What is wrong here?", b"fake-png-bytes", "image/png")
    assert turn.reply == "I see a traceback in main.py."
    assert len(llm.seen_parts[0]) == 2
    assert llm.seen_parts[0][1].inline_data.mime_type == "image/png"

    msgs = SessionRepository.get_session_messages(brain.session_id)
    assert msgs[0]["content"] == "[image/png attached] What is wrong here?"


def test_empty_image_file_and_invalid_chat_with_media_rejected(tmp_path):
    empty_img = tmp_path / "empty.png"
    empty_img.write_bytes(b"")

    llm = FakeVisionLLM([])
    toolkit = ComputerToolkit(FileToolkit([tmp_path]), llm)
    with pytest.raises(ValueError, match="empty"):
        toolkit.analyze_image_file(str(empty_img))

    brain = BradyBrain(llm_client=llm, allowed_roots=[tmp_path])
    with pytest.raises(ValueError, match="empty"):
        brain.chat("")
    with pytest.raises(ValueError, match="Media bytes"):
        brain.chat_with_media("Check this", b"", "image/png")
    with pytest.raises(ValueError, match="mime_type"):
        brain.chat_with_media("Check this", b"bytes", "   ")


def test_visual_click_two_stage_refinement_and_post_click_verification(tmp_path):
    from io import BytesIO
    import json
    from PIL import Image
    from core.safety import ApprovalRequiredError

    img = Image.new("RGB", (1920, 1080), color=(24, 24, 28))
    buf = BytesIO()
    img.save(buf, format="PNG")
    real_png = buf.getvalue()

    clicks = []

    class FakeGui:
        def click_at(self, x, y, button="left"):
            clicks.append((x, y, button))
            return {"clicked": True, "x": x, "y": y, "button": button, "window": "Chrome"}

    llm = FakeVisionLLM([
        FakeResponse(text=json.dumps({
            "found": True,
            "element_label": "Extensions tab",
            "x_1000": 700,
            "y_1000": 380,
            "x_px": 1344,
            "y_px": 410,
        })),
        FakeResponse(text=json.dumps({
            "found": True,
            "element_label": "Extensions tab",
            "x_px": 1352,
            "y_px": 418,
        })),
        FakeResponse(text="Extensions tab is now active and visible on screen."),
    ])

    tk = ComputerToolkit(
        file_toolkit=FileToolkit([tmp_path]),
        llm_client=llm,
        window_title_getter=lambda: "Google Chrome",
        screen_capturer=lambda: real_png,
        gui_toolkit=FakeGui(),
    )

    screen_info = tk.analyze_screen("Describe screen")
    assert screen_info["screen_width"] == 1920
    assert screen_info["screen_height"] == 1080
    # Restore scripted responses for visual_click
    llm._responses = [
        FakeResponse(text=json.dumps({
            "found": True,
            "element_label": "Extensions tab",
            "x_1000": 700,
            "y_1000": 380,
            "x_px": 1344,
            "y_px": 410,
        })),
        FakeResponse(text=json.dumps({
            "found": True,
            "element_label": "Extensions tab",
            "x_px": 1352,
            "y_px": 418,
        })),
        FakeResponse(text="Extensions tab is now active and visible on screen."),
    ]

    res = tk.visual_click("Extensions tab", verify=True)
    assert res["clicked"] is True
    assert (res["x"], res["y"]) == (1352, 418)
    assert clicks == [(1352, 418, "tap")]
    assert res["button"] == "tap"
    assert res["visually_verified"] is True
    assert "Extensions tab is now active" in res["verification"]

    # Sensitive target ('Send') still pauses for explicit approval before clicking
    llm._responses = [
        FakeResponse(text=json.dumps({
            "found": True,
            "element_label": "Send",
            "x_px": 900,
            "y_px": 700,
        })),
        FakeResponse(text=json.dumps({
            "found": True,
            "element_label": "Send",
            "x_px": 900,
            "y_px": 700,
        })),
    ]
    with pytest.raises(ApprovalRequiredError, match="Send"):
        tk.visual_click("Send button", verify=True)
    assert len(clicks) == 1
