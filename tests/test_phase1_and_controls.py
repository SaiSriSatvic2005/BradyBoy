from datetime import datetime
import json
from pathlib import Path
import sqlite3
import struct
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from pydantic import BaseModel
import pytest

from core.safety import has_forbidden_argument, redact_secrets
from core.tool_executor import MAX_TOOL_RESULT_CHARS, ToolExecutor, to_json_safe
from core.tool_registry import ToolRegistry
from intelligence.context_builder import ContextBuilder
from intelligence.fast_router import FastLocalRouter
from intelligence.local_vlm import LocalVLMClient, _select_relevant_tools
from intelligence.speaker_auth import SpeakerAuthenticator, cosine_similarity
from memory.database import close_thread_connections, get_connection
from memory.repositories import SessionRepository, SpeakerProfileRepository
from tools.file_tools import FileToolkit
from tools.gui_tools import GuiToolkit, _build_hdrop_bytes
from tools.window_tools import WindowToolkit


class _DummyArgs(BaseModel):
    value: str = ""


def test_schema_has_reminders_and_phase1_indexes(tmp_path):
    db_file = tmp_path / "fresh_schema.db"
    schema_sql = Path("database/schema.sql").read_text(encoding="utf-8")
    conn = sqlite3.connect(db_file)
    try:
        conn.executescript(schema_sql)
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        indexes = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='index'").fetchall()}
    finally:
        conn.close()

    assert "reminders" in tables
    expected_indexes = {
        "idx_messages_session_id_desc",
        "idx_sessions_last_active",
        "idx_audit_logs_created_at",
        "idx_audit_logs_decision_created",
        "idx_reminders_status_remind_at",
        "idx_memories_status_cat_updated",
        "idx_projects_status_updated",
        "idx_project_updates_project_id",
        "idx_relationships_person_id",
        "idx_tasks_status_id",
        "idx_pending_memory_status_exp",
        "idx_pending_memory_memory_id",
        "idx_interaction_type_ctx",
        "idx_pending_prefs_lookup",
        "idx_background_jobs_created_at",
        "idx_undo_logs_created_at",
    }
    assert expected_indexes.issubset(indexes)


def test_database_pooling_reuses_and_switches_on_path_change(tmp_path, monkeypatch):
    schema_sql = Path("database/schema.sql").read_text(encoding="utf-8")
    db_a = tmp_path / "a.db"
    db_b = tmp_path / "b.db"
    monkeypatch.setenv("BRADY_DB_PATH", str(db_a))
    c1 = get_connection(db_a)
    c1.executescript(schema_sql)
    raw1 = c1._conn
    c1.close()  # pooled proxy should keep socket open
    c2 = get_connection(db_a)
    assert c2._conn is raw1

    c3 = get_connection(db_b)
    c3.executescript(schema_sql)
    assert c3._conn is not raw1
    close_thread_connections()


def test_session_messages_from_end_returns_newest_tail():
    sid = SessionRepository.create_session("tail-check")
    for i in range(60):
        SessionRepository.append_message(sid, "user" if i % 2 == 0 else "model", f"msg-{i}")
    tail = SessionRepository.get_session_messages(sid, limit=12, from_end=True)
    assert [m["content"] for m in tail] == [f"msg-{i}" for i in range(48, 60)]
    head = SessionRepository.get_session_messages(sid, limit=5, from_end=False)
    assert [m["content"] for m in head] == [f"msg-{i}" for i in range(5)]


def test_context_builder_cache_ignores_audit_logs_and_invalidates_on_memory():
    cb = ContextBuilder()
    snap1 = cb._load_snapshot()
    stamp1 = cb._cached_stamp
    assert stamp1 is not None
    with get_connection() as conn:
        conn.execute(
            "INSERT INTO audit_logs (tool_name, risk_tier, decision, args_summary, outcome_summary) VALUES (?, ?, ?, ?, ?)",
            ("test_tool", "SAFE_READ", "allowed", "{}", "ok"),
        )
        conn.commit()
    snap2 = cb._load_snapshot()
    assert cb._cached_stamp == stamp1
    assert snap2 == snap1

    with get_connection() as conn:
        conn.execute(
            "INSERT INTO memories (category, memory_key, content, source, status) VALUES (?, ?, ?, ?, 'active')",
            ("preference", "editor_theme", "obsidian", "test"),
        )
        conn.commit()
    cb._load_snapshot()
    assert cb._cached_stamp != stamp1


def test_tool_registry_caches_and_filters_subset():
    reg = ToolRegistry()
    for name in ("alpha_tool", "beta_tool", "gamma_tool"):
        reg.register(
            name=name,
            description=f"desc {name}",
            handler=lambda value="": value,
            args_schema=_DummyArgs,
            risk_tier="SAFE_READ",
        )
    full1 = reg.to_gemini_tools()
    full2 = reg.to_gemini_tools()
    assert full1[0] is full2[0]
    subset = reg.to_gemini_tools(subset_names={"beta_tool"})
    fn_names = [d.name for d in subset[0].function_declarations]
    assert fn_names == ["beta_tool"]
    reg.register(
        name="delta_tool",
        description="desc delta",
        handler=lambda value="": value,
        args_schema=_DummyArgs,
        risk_tier="SAFE_READ",
    )
    full3 = reg.to_gemini_tools()
    assert full3[0] is not full1[0]


def test_tool_executor_redacts_truncates_and_handles_cycles():
    reg = ToolRegistry()
    secret = "ghp_1234567890abcdefghijklmnop123456"
    huge = "x" * (MAX_TOOL_RESULT_CHARS + 5000)

    def _leaky_handler(value: str = ""):
        cyclic: dict = {"token": secret, "blob": huge}
        cyclic["self"] = cyclic
        return cyclic

    reg.register(
        name="leaky",
        description="leaky test tool",
        handler=_leaky_handler,
        args_schema=_DummyArgs,
        risk_tier="SAFE_READ",
    )
    res = ToolExecutor(reg).execute("leaky", {})
    assert res["success"] is True
    payload = res["result"]
    assert secret not in json.dumps(payload)
    assert payload["self"] == "[CIRCULAR_REF]"
    assert len(payload["blob"]) < MAX_TOOL_RESULT_CHARS + 80
    assert to_json_safe(payload)["token"] == "[REDACTED_SECRET]"


def test_safety_expanded_guards():
    assert has_forbidden_argument({"path": r"C:\Users\me\.ssh\id_ed25519"}, checks_paths=True) is not None
    assert has_forbidden_argument({"output_path": r"C:\certs\server.pem"}, checks_paths=True) is not None
    assert has_forbidden_argument({"dest": r"C:\Users\me\.aws\credentials"}, checks_paths=True) is not None
    for tok in (
        "ghp_1234567890abcdefghijklmnop123456",
        "github_pat_11ABCDE1234567890abcdef12345",
        "xoxb-1234567890-1234567890-abcdef",
        "AKIAIOSFODNN7EXAMPLE",
        "ya29.a0AfH6SMB_exampletokenvalue123456",
    ):
        assert "[REDACTED_SECRET]" in redact_secrets(f"key={tok}")


def test_plan_batch_rename_collision_terminates(tmp_path):
    tk = FileToolkit(allowed_roots=[tmp_path])
    (tmp_path / "a.txt").write_text("1", encoding="utf-8")
    (tmp_path / "b.txt").write_text("2", encoding="utf-8")
    today = datetime.now().strftime("%Y-%m-%d")
    # Directories match desired.exists() while not in candidate_paths (files only),
    # forcing multiple iterations of the collision loop that previously hung forever.
    (tmp_path / f"{today}_Asset_01.txt").mkdir()
    (tmp_path / f"{today}_Asset_01_1.txt").mkdir()
    plan = tk.plan_batch_rename(str(tmp_path), label="Asset", extensions=[".txt"])
    dst_names = [Path(item["dst"]).name for item in plan["moves"]]
    assert len(dst_names) == len(set(dst_names))
    assert f"{today}_Asset_01_2.txt" in dst_names


def test_local_vlm_word_boundaries_and_malformed_json_guard():
    tools = [
        {"type": "function", "function": {"name": "capture_photo", "description": "camera"}},
        {"type": "function", "function": {"name": "get_time", "description": "current time"}},
        {"type": "function", "function": {"name": "inspect_app_ui", "description": "ui tree"}},
        {"type": "function", "function": {"name": "open_application", "description": "launch app"}},
        {"type": "function", "function": {"name": "set_volume", "description": "volume"}},
        {"type": "function", "function": {"name": "set_brightness", "description": "brightness"}},
        {"type": "function", "function": {"name": "copy_image_to_clipboard", "description": "copy image"}},
        {"type": "function", "function": {"name": "select_file_in_dialog", "description": "dialog"}},
        {"type": "function", "function": {"name": "dummy_extra", "description": "extra"}},
    ]
    selected = _select_relevant_tools(tools, [{"role": "user", "content": "it became clear to build a summary"}], max_tools=4)
    names = [t["function"]["name"] for t in selected]
    assert "capture_photo" not in names
    assert "inspect_app_ui" not in names

    wrapped = LocalVLMClient._wrap_response(
        "",
        [
            {"function": {"name": "set_volume", "arguments": "{bad json"}},
            {"function": {"name": "get_time", "arguments": "{}"}},
        ],
    )
    assert len(wrapped.function_calls) == 1
    assert wrapped.function_calls[0].name == "get_time"


def test_fast_router_volume_brightness_mute_routes():
    fake_exec = MagicMock()
    fake_exec.execute.return_value = {"success": True, "result": {"level": 40}}
    fake_brain = SimpleNamespace(executor=fake_exec)
    router = FastLocalRouter(fake_brain)

    r1 = router.try_execute("set volume to 40%")
    assert r1 is not None and "40%" in r1.reply
    fake_exec.execute.assert_called_with("set_volume", {"level": 40}, approved=False)

    r2 = router.try_execute("set brightness to 70%")
    assert r2 is not None and "70%" in r2.reply
    fake_exec.execute.assert_called_with("set_brightness", {"level": 70}, approved=False)

    r3 = router.try_execute("mute")
    assert r3 is not None and "Muted" in r3.reply
    fake_exec.execute.assert_called_with("set_mute", {"muted": True}, approved=False)


def test_hdrop_bytes_and_clipboard_non_text_preservation(tmp_path):
    p = tmp_path / "paint.png"
    p.write_bytes(b"fake")
    blob = _build_hdrop_bytes([str(p)])
    p_files, _, _, _, f_wide = struct.unpack("<IIIII", blob[:20])
    assert p_files == 20 and f_wide == 1
    decoded = blob[20:].decode("utf-16le")
    assert str(p) in decoded and decoded.endswith("\0\0")

    mock_write = MagicMock()
    gui = GuiToolkit(
        backend=MagicMock(),
        window_title_getter=lambda: "Notepad",
        clipboard_reader=lambda: "hello",
        clipboard_writer=mock_write,
    )
    with patch("tools.gui_tools._clipboard_has_text", return_value=False):
        res = gui.read_focused_editor()
        assert res["content"] == "hello"
        mock_write.assert_not_called()


def test_window_toolkit_tile_enumerates_once():
    backend = MagicMock()
    backend.list_windows.return_value = [
        {"handle": 1, "title": "Chrome", "raw_title": "Chrome", "process_name": "chrome.exe", "is_sensitive": False},
        {"handle": 2, "title": "Notepad", "raw_title": "Notepad", "process_name": "notepad.exe", "is_sensitive": False},
    ]
    backend.get_work_area.return_value = {"left": 0, "top": 0, "width": 1920, "height": 1040}
    backend.set_window_bounds.return_value = True
    backend.focus_handle.return_value = True

    tk = WindowToolkit(backend=backend)
    res = tk.tile_windows(["chrome", "notepad"], layout="split_50_50")
    assert res["tiled"] is True
    assert backend.list_windows.call_count == 1


def test_speaker_auth_caches_owner_vector_and_cosine_numpy():
    v1 = [1.0, 2.0, 3.0, 4.0]
    v2 = [2.0, 4.0, 6.0, 8.0]
    assert pytest.approx(cosine_similarity(v1, v2), abs=1e-9) == 1.0
    assert cosine_similarity([0.0, 0.0], [1.0, 2.0]) == 0.0

    SpeakerProfileRepository.upsert_profile("owner", [0.6, 0.8], sample_count=1)
    auth = SpeakerAuthenticator(embedder=lambda _b: [0.6, 0.8], threshold=0.75)
    r1 = auth.verify_speaker(b"wav1")
    assert r1.verified is True
    cached = auth._owner_vec_cache
    assert cached is not None
    r2 = auth.verify_speaker(b"wav2")
    assert r2.verified is True
    assert auth._owner_vec_cache[1] is cached[1]
    auth.delete_profile("owner")
    assert auth._owner_vec_cache is None


def test_brain_registry_binds_summarize_browser_to_docx_without_nameerror():
    from agent.brain import _build_default_registry

    dummy_llm = MagicMock()
    reg = _build_default_registry(
        file_toolkit=MagicMock(),
        system_toolkit=MagicMock(),
        browser_toolkit=MagicMock(),
        computer_toolkit=MagicMock(),
        live_browser=MagicMock(),
        gui_toolkit=MagicMock(),
        sensor_toolkit=MagicMock(),
        window_toolkit=MagicMock(),
        uia_toolkit=MagicMock(),
        doc_toolkit=MagicMock(),
        paint_toolkit=MagicMock(),
        llm_client=dummy_llm,
    )
    td = reg.get("summarize_browser_to_docx")
    assert td is not None
    with patch("tools.web_digest.summarize_browser_to_docx", return_value={"ok": True}) as mock_fn:
        out = td.handler(url="https://example.com", instruction="summarize", open_after=False)
    assert out == {"ok": True}
    assert mock_fn.call_args.kwargs["llm_client"] is dummy_llm
