from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
import sqlite3
from unittest.mock import patch

from fastapi.testclient import TestClient
import pytest

from core.recall_lite import RecallLite
from core.skills import SkillStore
from core.task_state import TaskStateLedger
from core.tool_executor import ToolExecutor
from core.tool_registry import ToolArgs, ToolRegistry
from interfaces.api.app import create_app
from interfaces.windows_node.screen_overlay import ScreenOverlay
from memory.database import prune_audit_logs
from memory.fts_memory import search_memories_hybrid, supersede_memory
from memory.memory_manager import delete_memory, save_memory, update_memory
from pydantic import Field
from tools.file_tools import FileToolkit
from tools.teaching_mode import show_teaching_steps


class _EchoArgs(ToolArgs):
    msg: str = Field(..., min_length=1)


class _DummyGui:
    def __init__(self):
        self.calls = []

    def click_at(self, x: int, y: int, button: str = "tap"):
        self.calls.append(("click_at", x, y, button))

    def scroll(self, clicks: int):
        self.calls.append(("scroll", clicks))

    def type_text(self, text: str):
        self.calls.append(("type_text", text))

    def press_hotkey(self, keys: list[str]):
        self.calls.append(("press_hotkey", list(keys)))


class _DummyBrain:
    def __init__(self, db_path: Path):
        self.skill_store = SkillStore(db_path=db_path)
        self.recall_lite = RecallLite(db_path=db_path)
        self.task_state = TaskStateLedger()
        self.gui_toolkit = _DummyGui()
        reg = ToolRegistry()
        reg.register("echo", "Echo msg", lambda msg: {"echoed": msg}, args_schema=_EchoArgs)
        self.executor = ToolExecutor(reg, task_state=self.task_state)
        self.engine = type("_E", (), {"pending_approval_info": lambda self: None, "pending_approval_id": lambda self: None})()
        self.llm = type("_L", (), {"mode": "cloud", "last_route": "cloud"})()

    def set_overlay_notifier(self, _notifier):
        pass

    def cancel_pending_tool(self):
        pass

    def end_session(self, _use_llm=False):
        pass


@pytest.fixture()
def temp_db(tmp_path, monkeypatch):
    db_path = tmp_path / "test_phase3.db"
    monkeypatch.setenv("BRADY_DB_PATH", str(db_path))
    schema_sql = (Path(__file__).resolve().parents[1] / "database" / "schema.sql").read_text(encoding="utf-8")
    conn = sqlite3.connect(db_path)
    try:
        conn.executescript(schema_sql)
        conn.commit()
    finally:
        conn.close()
    return db_path


def test_skill_store_crud_and_safe_replay(temp_db):
    store = SkillStore(db_path=temp_db)
    saved = store.save_skill(
        "Morning Echo",
        [{"tool": "echo", "args": {"msg": "Hello {{name}}"}}],
        trigger_phrase="morning echo",
        description="Greets user",
    )
    assert saved["saved"] is True
    assert saved["params"] == ["name"]

    listed = store.list_skills()
    assert len(listed) == 1
    assert listed[0]["name"] == "Morning Echo"

    with pytest.raises(ValueError, match="recursion"):
        store.save_skill("Bad", [{"tool": "run_skill", "args": {"identifier": "x"}}])

    reg = ToolRegistry()
    reg.register("echo", "Echo", lambda msg: {"echoed": msg}, args_schema=_EchoArgs)
    reg.register("boom", "Fail", lambda: (_ for _ in ()).throw(RuntimeError("drift")))
    reg.register("danger", "Needs approval", lambda: "ok", risk_tier="EXTERNAL_OR_OS")
    ex = ToolExecutor(reg)

    missing = store.run_skill(saved["id"], ex, params={})
    assert missing["ok"] is False
    assert "name" in missing["error"]

    ok = store.run_skill(saved["id"], ex, params={"name": "Brady"})
    assert ok["ok"] is True
    assert ok["llm_tokens_used"] == 0
    assert ok["steps"][0]["output"] == {"echoed": "Hello Brady"}

    fail_skill = store.save_skill("FailStop", [{"tool": "boom", "args": {}}, {"tool": "echo", "args": {"msg": "never"}}])
    fail_res = store.run_skill(fail_skill["id"], ex)
    assert fail_res["ok"] is False
    assert fail_res["completed_steps"] == 0
    assert len(fail_res["steps"]) == 1

    gate_skill = store.save_skill("GateStop", [{"tool": "danger", "args": {}}])
    gate_res = store.run_skill(gate_skill["id"], ex)
    assert gate_res["ok"] is False
    assert gate_res["approval_required"] is True

    deleted = store.delete_skill(saved["id"])
    assert deleted["deleted"] is True


def test_recall_lite_privacy_search_and_prune(temp_db):
    recall = RecallLite(db_path=temp_db, retention_days=7)
    blocked_1 = recall.record_event(app_name="1Password", window_title="1Password Vault", action_summary="copy")
    blocked_2 = recall.record_event(app_name="Brave", window_title="Incognito - Banking", action_summary="browse")
    assert blocked_1["recorded"] is False and "privacy_blocked" in blocked_1["reason"]
    assert blocked_2["recorded"] is False and "privacy_blocked" in blocked_2["reason"]

    ok = recall.record_event(app_name="VS Code", window_title="brain.py - Brady", action_summary="Edited tool registry")
    dup = recall.record_event(app_name="VS Code", window_title="brain.py - Brady", action_summary="Edited tool registry")
    assert ok["recorded"] is True
    assert dup["recorded"] is False and dup["reason"] == "duplicate"

    hits = recall.search_timeline("registry")
    assert len(hits) == 1
    assert "brain.py" in hits[0]["window_title"]

    old_iso = (datetime.now(timezone.utc) - timedelta(days=30)).isoformat()
    conn = sqlite3.connect(temp_db)
    conn.execute(
        "INSERT INTO recall_events (app_name, window_title, action_summary, domain, recorded_at) VALUES (?, ?, ?, ?, ?)",
        ("OldApp", "Old Title", "Old Action", "", old_iso),
    )
    conn.commit()
    conn.close()

    removed = recall.prune_old_events(days=7)
    assert removed == 1
    assert recall.clear_all() == 1


def test_fts_memory_bitemporal_and_sync(temp_db):
    s1 = save_memory("preference", "Prefers dark obsidian UI theme", "user_ui")
    s2 = save_memory("skill", "Builds Flutter and Python FastAPI apps", "user_ui")
    assert s1["success"] and s2["success"]

    hits = search_memories_hybrid("obsidian", db_path=temp_db)
    assert len(hits) == 1
    assert "obsidian" in hits[0]["content"].lower()

    upd = update_memory(s1["memory_id"], "Prefers pearl daylight UI theme")
    assert upd["success"]
    assert search_memories_hybrid("obsidian", db_path=temp_db) == []
    assert len(search_memories_hybrid("pearl", db_path=temp_db)) == 1

    sup = supersede_memory(s1["memory_id"], "Prefers auto-adaptive glass theme", db_path=temp_db)
    assert sup["success"]
    assert len(search_memories_hybrid("adaptive", db_path=temp_db)) == 1
    assert search_memories_hybrid("pearl", db_path=temp_db) == []

    assert delete_memory(s2["memory_id"])["success"]
    assert search_memories_hybrid("flutter", db_path=temp_db) == []


def test_teaching_mode_and_overlay_default_border():
    captured = []
    res = show_teaching_steps(
        [{"label": "Click Settings", "x": 100, "y": 200, "w": 80, "h": 36}],
        overlay_notifier=captured.append,
        window_title="Brady",
    )
    assert res["ok"] is True and res["delivered_to_overlay"] is True
    assert captured[0]["kind"] == "teaching_steps"
    assert captured[0]["steps"][0]["number"] == 1

    ov = ScreenOverlay()
    assert ov.show_edge_border is False
    ov.show_teaching_steps(res["steps"], window_title="Brady")
    ev = ov._queue.get_nowait()
    assert ev["kind"] == "teaching_steps"


def test_disk_usage_and_duplicate_finder(tmp_path):
    root = tmp_path / "files"
    sub = root / "docs"
    sub.mkdir(parents=True)
    payload = b"A" * 2048
    (root / "dup1.bin").write_bytes(payload)
    (sub / "dup2.bin").write_bytes(payload)
    (root / "same_size_diff.bin").write_bytes(b"B" * 2048)
    (root / ".env").write_text("SECRET=123", encoding="utf-8")

    tk = FileToolkit([root])
    usage = tk.analyze_disk_usage(str(root), max_depth=2, top_n=10)
    assert usage["scanned_files"] == 3  # .env skipped
    assert usage["total_bytes"] == 2048 * 3
    assert any(f["name"] == "docs" for f in usage["top_folders"])

    dups = tk.find_duplicate_files(str(root), min_bytes=512)
    assert dups["duplicate_group_count"] == 1
    assert dups["total_reclaimable_bytes"] == 2048
    assert len(dups["groups"][0]["files"]) == 2


def test_prune_audit_logs(temp_db):
    conn = sqlite3.connect(temp_db)
    for i in range(120):
        ts = "2020-01-01 00:00:00" if i < 15 else "2026-12-20 00:00:00"
        conn.execute(
            "INSERT INTO audit_logs (tool_name, risk_tier, decision, args_summary, outcome_summary, duration_ms, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
            ("echo", "SAFE_READ", "allowed", "{}", "ok", 5.0, ts),
        )
    conn.commit()
    conn.close()

    removed = prune_audit_logs(max_days=60, max_rows=100, db_path=temp_db)
    assert removed == 20


def test_phase3_api_endpoints(temp_db):
    brain = _DummyBrain(temp_db)
    app = create_app(brain=brain, api_token="test-tok", enable_reminder_loop=False)
    headers = {"Authorization": "Bearer test-tok"}
    client = TestClient(app)

    # Memories POST / GET(FTS) / PUT / DELETE
    m_create = client.post("/memories", headers=headers, json={"category": "preference", "content": "Likes calm jazz music"})
    assert m_create.status_code == 200
    mid = m_create.json()["memory_id"]
    m_search = client.get("/memories?keyword=jazz", headers=headers)
    assert m_search.status_code == 200 and len(m_search.json()["memories"]) == 1
    m_edit = client.put(f"/memories/{mid}", headers=headers, json={"content": "Likes lo-fi study music"})
    assert m_edit.status_code == 200
    assert client.delete(f"/memories/{mid}", headers=headers).status_code == 200

    # Skills CRUD + run
    s_create = client.post(
        "/skills",
        headers=headers,
        json={"name": "Say Hi", "steps": [{"tool": "echo", "args": {"msg": "hi {{who}}"}}]},
    )
    assert s_create.status_code == 200
    sid = s_create.json()["id"]
    assert len(client.get("/skills", headers=headers).json()["skills"]) == 1
    s_run = client.post(f"/skills/{sid}/run", headers=headers, json={"params": {"who": "user"}})
    assert s_run.status_code == 200 and s_run.json()["ok"] is True
    assert client.delete(f"/skills/{sid}", headers=headers).status_code == 200

    # Recall Lite search + clear
    brain.recall_lite.record_event(app_name="Code", window_title="app.py", action_summary="Added Phase 3 APIs")
    r_get = client.get("/recall/search?q=Phase", headers=headers)
    assert r_get.status_code == 200 and len(r_get.json()["events"]) == 1
    assert client.delete("/recall", headers=headers).json()["cleared"] is True

    # Traces Flight Recorder
    tr = client.get("/traces/recent?limit=20", headers=headers)
    assert tr.status_code == 200
    assert "avg_duration_ms" in tr.json() and "loop_blocked_count" in tr.json()

    # Trackpad respects sensitive windows & calls GuiToolkit properly
    with patch("tools.computer_tools.get_active_window_title", return_value="Notepad"), \
         patch("tools.computer_tools.ensure_dpi_aware"), \
         patch("pyautogui.size", return_value=(1000, 1000)):
        tp_click = client.post("/desktop/trackpad", headers=headers, json={"action": "click", "x_norm": 0.5, "y_norm": 0.25})
        assert tp_click.status_code == 200
        assert ("click_at", 500, 250, "tap") in brain.gui_toolkit.calls

    with patch("tools.computer_tools.get_active_window_title", return_value="1Password"), \
         patch("tools.computer_tools.ensure_dpi_aware"):
        tp_block = client.post("/desktop/trackpad", headers=headers, json={"action": "type", "text": "secret"})
        assert tp_block.status_code == 403
