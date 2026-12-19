from types import SimpleNamespace

from fastapi.testclient import TestClient

from agent.brain import BradyBrain
from config.settings import ensure_first_run_env, save_env_values
from intelligence.speaker_auth import SpeakerAuthenticator
import interfaces.api.app as app_mod


def test_env_helpers_preserve_tokens_and_reject_newlines(tmp_path):
    env_file = tmp_path / ".env"
    ensure_first_run_env(env_file)
    first = env_file.read_text(encoding="utf-8")
    assert "BRADY_API_TOKEN=" in first
    assert "BRADY_API_HOST=0.0.0.0" in first
    assert "GEMINI_API_KEY=\n" in first

    tok_line = next(ln for ln in first.splitlines() if ln.startswith("BRADY_API_TOKEN="))
    token = tok_line.split("=", 1)[1].strip()
    assert len(token) >= 20

    save_env_values({"GEMINI_API_KEY": "AIzaTestKey123456\nEVIL=1"}, env_path=env_file)
    updated = env_file.read_text(encoding="utf-8")
    assert f"BRADY_API_TOKEN={token}" in updated
    assert "GEMINI_API_KEY=AIzaTestKey123456EVIL=1" in updated
    assert "\nEVIL=1" not in updated


def test_setup_status_and_config_hot_updates_key_without_leaking_secret(tmp_path, monkeypatch):
    env_file = tmp_path / ".env"
    ensure_first_run_env(env_file)
    monkeypatch.setattr(app_mod, "ENV_FILE", env_file)
    monkeypatch.setattr(app_mod, "DATA_ROOT", tmp_path)

    fake_cloud = SimpleNamespace(api_key="", _client="stale")

    def _set_api_key(val: str):
        fake_cloud.api_key = val
        fake_cloud._client = None

    fake_cloud.set_api_key = _set_api_key
    fake_llm = SimpleNamespace(cloud=fake_cloud, mode="hybrid")
    brain = BradyBrain(llm_client=fake_llm, allowed_roots=[tmp_path])
    app = app_mod.create_app(
        brain=brain,
        api_token="setup-test-tok",
        enable_reminder_loop=False,
        speaker_auth=SpeakerAuthenticator(embedder=lambda _b: [1.0, 0.0], threshold=0.6),
    )
    hdr = {"Authorization": "Bearer setup-test-tok"}

    with TestClient(app) as client:
        st0 = client.get("/setup/status", headers=hdr)
        assert st0.status_code == 200
        # TestClient must be auth-gated
        assert client.get("/setup/status").status_code == 401

        saved = client.post("/setup/config", json={"gemini_api_key": "AIzaBrandNewKey999"}, headers=hdr)
        assert saved.status_code == 200
        body = saved.json()
        assert body["saved"] is True
        assert body["gemini_api_key_configured"] is True
        assert "AIzaBrandNewKey999" not in saved.text
        assert fake_cloud.api_key == "AIzaBrandNewKey999"
        assert fake_cloud._client is None
        assert "GEMINI_API_KEY=AIzaBrandNewKey999" in env_file.read_text(encoding="utf-8")

        # Short garbage key rejected
        bad = client.post("/setup/config", json={"gemini_api_key": "short"}, headers=hdr)
        assert bad.status_code == 400


def test_token_verifier_strips_bom_quotes_and_whitespace_but_stays_fail_closed():
    from interfaces.api.auth import TokenVerifier

    v = TokenVerifier('\ufeff"abc_123_secret"\n')
    assert v.expected_token == "abc_123_secret"
    assert v.matches("abc_123_secret") is True
    assert v.matches("  abc_123_secret\u200b ") is True
    assert v.matches('"abc_123_secret"') is True
    assert v.matches("wrong") is False
    assert v.matches("") is False
    assert v.matches(None) is False
