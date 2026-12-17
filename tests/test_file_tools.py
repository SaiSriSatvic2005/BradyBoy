from types import SimpleNamespace
import pytest
from google.genai import types

from agent.brain import BradyBrain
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


class FakeFileLLM:
    def __init__(self, responses):
        self._responses = list(responses)

    def generate(self, contents, system_instruction="", tools=None, model=None):
        return self._responses.pop(0)


def test_path_jail_blocks_outside_root_and_protected_files(tmp_path):
    allowed = tmp_path / "sandbox"
    allowed.mkdir()
    outside = tmp_path / "secret_outside.txt"
    outside.write_text("private", encoding="utf-8")

    toolkit = FileToolkit([allowed])

    with pytest.raises(PermissionError, match="outside permitted"):
        toolkit.read_file(str(outside))

    env_file = allowed / ".env"
    env_file.write_text("GEMINI_API_KEY=secret123", encoding="utf-8")
    with pytest.raises(PermissionError, match="forbidden"):
        toolkit.read_file(str(env_file))


def test_read_file_redacts_embedded_secrets(tmp_path):
    notes = tmp_path / "notes.txt"
    notes.write_text('Notes: password="super_secret_pw"\nLine 2', encoding="utf-8")

    toolkit = FileToolkit([tmp_path])
    res = toolkit.read_file(str(notes))
    assert "super_secret_pw" not in res["content"]
    assert "[REDACTED_SECRET]" in res["content"]


def test_read_file_rejects_binary_files_cleanly(tmp_path):
    binary = tmp_path / "photo.bin"
    binary.write_bytes(b"\x89PNG\r\n\x1a\n\xff\xfe")

    toolkit = FileToolkit([tmp_path])
    with pytest.raises(ValueError, match="binary"):
        toolkit.read_file(str(binary))


def test_dry_run_preview_execute_with_approval_and_undo_restores_all_files(tmp_path):
    downloads = tmp_path / "Downloads"
    downloads.mkdir()
    pdf = downloads / "notes.pdf"
    img = downloads / "photo.png"
    pdf.write_text("pdf-bytes", encoding="utf-8")
    img.write_text("img-bytes", encoding="utf-8")

    llm = FakeFileLLM([
        FakeResponse(function_calls=[FakeCall("plan_organize_directory", {"directory": str(downloads)})]),
        FakeResponse(function_calls=[FakeCall("execute_organize_directory", {"directory": str(downloads)})]),
        FakeResponse(text="Organized your Downloads folder into Documents and Images."),
    ])

    brain = BradyBrain(llm_client=llm, allowed_roots=[downloads])

    # Dry-run executes automatically (SAFE_READ) -> then pauses on execute_organize_directory (EXTERNAL_OR_OS)
    paused = brain.chat("Organize my downloads folder")
    assert paused.approval_request is not None
    assert paused.approval_request.tool == "execute_organize_directory"

    # Before approval, files must STILL be in original loose spots!
    assert pdf.exists()
    assert img.exists()

    # User approves -> files move cleanly
    done = brain.resolve_pending_tool(approved=True)
    assert "Organized your Downloads" in done.reply
    assert not pdf.exists()
    assert (downloads / "Documents" / "notes.pdf").exists()
    assert (downloads / "Images" / "photo.png").exists()

    # Undo restores every single file to original location & cleans up empty folders!
    undone = brain.file_toolkit.undo_file_action()
    assert undone["success"] is True
    assert undone["reverted_count"] == 2
    assert pdf.exists()
    assert img.exists()
    assert not (downloads / "Documents").exists()
    assert not (downloads / "Images").exists()


def test_organize_handles_category_named_file_and_rolls_back_on_db_error(tmp_path):
    from memory.database import get_connection

    folder = tmp_path / "messy"
    folder.mkdir()
    other_file = folder / "Other"
    other_file.write_text("loose extensionless file", encoding="utf-8")

    toolkit = FileToolkit([tmp_path])
    res = toolkit.execute_organize_directory(str(folder))
    assert res["moved_count"] == 1
    assert (folder / "Other" / "Other").is_file()

    # If undo_logs table fails during a later organize, moved files must roll back on disk
    extra = folder / "report.txt"
    extra.write_text("hello", encoding="utf-8")
    conn = get_connection()
    conn.execute("DROP TABLE undo_logs")
    conn.commit()
    conn.close()

    with pytest.raises(Exception):
        toolkit.execute_organize_directory(str(folder))
    assert extra.exists()


def test_undo_blocks_tampered_manifest_outside_target(tmp_path):
    import json
    from memory.database import get_connection

    allowed = tmp_path / "allowed"
    outside = tmp_path / "outside"
    allowed.mkdir()
    outside.mkdir()
    victim = outside / "secret.txt"
    victim.write_text("stay", encoding="utf-8")

    conn = get_connection()
    conn.execute(
        "INSERT INTO undo_logs (action_type, target_dir, manifest_json) VALUES (?, ?, ?)",
        ("organize_directory", str(allowed), json.dumps([{"src": str(allowed / "x.txt"), "dst": str(victim)}])),
    )
    conn.commit()
    conn.close()

    toolkit = FileToolkit([allowed])
    with pytest.raises(PermissionError):
        toolkit.undo_file_action()
