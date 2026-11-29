import pytest

from registry.backends import FakeBackend, ManagedAgentsBackend
from registry.service import backend_from_env, has_claude_credentials

CRED_VARS = ["ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_PROFILE",
             "ANTHROPIC_FEDERATION_RULE_ID", "REGISTRY_BACKEND"]


@pytest.fixture
def clean_env(monkeypatch, tmp_path):
    for var in CRED_VARS:
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("ANTHROPIC_CONFIG_DIR", str(tmp_path / "anthropic"))
    return tmp_path / "anthropic"


def test_no_credentials_uses_fake(clean_env):
    assert not has_claude_credentials()
    assert isinstance(backend_from_env(), FakeBackend)


def test_ant_login_profile_is_detected(clean_env, monkeypatch):
    # `ant auth login` stores tokens under <config dir>/credentials/<profile>.json
    (clean_env / "credentials").mkdir(parents=True)
    (clean_env / "credentials" / "default.json").write_text("{}")
    assert has_claude_credentials()
    # Don't build a real SDK client from the dummy profile.
    monkeypatch.setattr("registry.service.ManagedAgentsBackend", lambda: "managed-agents")
    assert backend_from_env() == "managed-agents"


def test_api_key_is_detected(clean_env, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-test")
    assert isinstance(backend_from_env(), ManagedAgentsBackend)


def test_explicit_choice_wins(clean_env, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-test")
    monkeypatch.setenv("REGISTRY_BACKEND", "fake")
    assert isinstance(backend_from_env(), FakeBackend)
