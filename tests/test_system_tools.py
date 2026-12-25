import subprocess
from types import SimpleNamespace
import pytest
from google.genai import types

from agent.brain import BradyBrain
from tools.file_tools import FileToolkit
from tools.system_tools import SystemToolkit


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


class FakeSystemLLM:
    def __init__(self, responses):
        self._responses = list(responses)

    def generate(self, contents, system_instruction="", tools=None, model=None):
        return self._responses.pop(0)


def test_inspect_project_status_works_on_any_permitted_repo(tmp_path):
    project = tmp_path / "my_flutter_app"
    project.mkdir()
    (project / "pubspec.yaml").write_text("name: my_app", encoding="utf-8")

    subprocess.run(["git", "init"], cwd=str(project), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=str(project), check=True)
    subprocess.run(["git", "config", "user.name", "Tester"], cwd=str(project), check=True)
    subprocess.run(["git", "add", "pubspec.yaml"], cwd=str(project), check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=str(project), check=True, capture_output=True)
    (project / "untracked.txt").write_text("wip", encoding="utf-8")

    toolkit = SystemToolkit(FileToolkit([tmp_path]))
    status = toolkit.inspect_project_status(str(project))

    assert "Flutter/Dart" in status["project_types"]
    assert status["is_git_repo"] is True
    assert "untracked.txt" in "\n".join(status["changed_files"])
    assert "init" in "\n".join(status["recent_commits"])


def test_system_tools_reject_unlisted_apps_and_outside_paths(tmp_path):
    allowed = tmp_path / "workspace"
    allowed.mkdir()
    outside = tmp_path / "outside_secret"
    outside.mkdir()

    launched_cmds = []
    toolkit = SystemToolkit(
        FileToolkit([allowed]),
        launcher=lambda cmd: launched_cmds.append(cmd) or 999,
    )

    with pytest.raises(PermissionError, match="blocked by safety policy"):
        toolkit.open_application("powershell_hack")

    with pytest.raises(PermissionError, match="blocked by safety policy"):
        toolkit.open_application("regedit")

    with pytest.raises(FileNotFoundError, match="not installed"):
        toolkit.open_application("definitely_nonexistent_app_xyz")

    with pytest.raises(PermissionError, match="outside permitted"):
        toolkit.open_application("vscode", str(outside))

    assert launched_cmds == []


def test_open_vscode_and_check_project_without_approval_prompt(tmp_path):
    proj = tmp_path / "demo_proj"
    proj.mkdir()
    (proj / "main.py").write_text("print('hi')", encoding="utf-8")

    launched_cmds = []
    llm = FakeSystemLLM([
        FakeResponse(function_calls=[
            FakeCall("open_application", {"app_name": "vscode", "target_path": str(proj)}),
            FakeCall("inspect_project_status", {"directory": str(proj)}),
        ]),
        FakeResponse(text="Opened VS Code on demo_proj and verified it is a Python project."),
    ])

    brain = BradyBrain(
        llm_client=llm,
        allowed_roots=[proj],
        app_launcher=lambda cmd: launched_cmds.append(cmd) or 4321,
    )

    done = brain.chat("Open VS Code and check my project")
    assert done.approval_request is None
    assert len(launched_cmds) == 1
    assert launched_cmds[0][-1] == str(proj.resolve())
    assert "Python" in done.reply


def test_power_action_validation_approval_and_cancel(tmp_path):
    power_calls = []

    def fake_power(action, delay):
        power_calls.append((action, delay))
        return {"executed": True, "action": action, "delay_seconds": delay}

    toolkit = SystemToolkit(FileToolkit([tmp_path]), power_runner=fake_power)
    with pytest.raises(ValueError, match="Unsupported power action"):
        toolkit.power_action("format_disk")

    with pytest.raises(ValueError, match="between 10 and 3600"):
        toolkit.power_action("shutdown", delay_seconds=0)

    llm = FakeSystemLLM([
        FakeResponse(function_calls=[FakeCall("power_action", {"action": "shutdown", "delay_seconds": 30})]),
        FakeResponse(text="Shutdown scheduled in 30 seconds."),
        FakeResponse(function_calls=[FakeCall("cancel_pending_shutdown", {})]),
        FakeResponse(text="Cancelled the scheduled shutdown."),
    ])

    brain = BradyBrain(llm_client=llm, allowed_roots=[tmp_path], power_runner=fake_power)
    paused = brain.chat("Shut down my PC")
    assert paused.approval_request is not None
    assert paused.approval_request.tool == "power_action"
    assert power_calls == []

    approved = brain.resolve_pending_tool(approved=True)
    assert "30 seconds" in approved.reply
    assert power_calls == [("shutdown", 30)]

    # Cancelling shutdown does NOT block behind Tier-2 confirmation
    cancelled = brain.chat("Cancel shutdown!")
    assert cancelled.approval_request is None
    assert "Cancelled" in cancelled.reply
    assert power_calls[-1][0] == "cancel_shutdown"


def test_default_power_runner_handles_os_errors_and_utf8_safely(monkeypatch):
    from types import SimpleNamespace
    import tools.system_tools as system_tools

    monkeypatch.setattr(system_tools.sys, "platform", "win32")

    calls = []

    def boom_suspend(hibernate, force_critical, disable_wake):
        calls.append((hibernate, force_critical, disable_wake))
        raise OSError("Sleep unavailable")

    fake_windll = SimpleNamespace(powrprof=SimpleNamespace(SetSuspendState=boom_suspend))
    monkeypatch.setattr(system_tools.ctypes, "windll", fake_windll)
    sleep_res = system_tools._default_power_runner("sleep", 30)
    assert calls == [(False, False, False)]
    assert sleep_res["executed"] is False
    assert "Sleep unavailable" in sleep_res["detail"]

    seen_kwargs = {}

    def fake_run(cmd, **kwargs):
        seen_kwargs.update(kwargs)
        raise subprocess.TimeoutExpired(cmd=cmd, timeout=5)

    monkeypatch.setattr(system_tools.subprocess, "run", fake_run)
    shutdown_res = system_tools._default_power_runner("shutdown", 30)
    assert shutdown_res["executed"] is False
    assert seen_kwargs["encoding"] == "utf-8"
    assert seen_kwargs["errors"] == "replace"
