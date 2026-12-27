"""Unit tests for BYOK vs platform credential resolution and metering."""
import pytest

from src.agent_framework.llm_credentials import (
    LLMCredentialError,
    PlatformLLMConfig,
    resolve,
)


@pytest.mark.unit
def test_complete_user_config_is_byok():
    cred = resolve(
        {"api_key": "sk-x", "base_url": "https://provider/v1", "model": "m"},
        user_id="u1",
    )
    assert cred.is_byok
    assert cred.base_url == "https://provider/v1"
    assert cred.model == "m"


@pytest.mark.unit
def test_byok_key_is_never_repr_ed():
    cred = resolve(
        {"api_key": "super-secret-key", "base_url": "https://p/v1", "model": "m"},
        user_id="u1",
    )
    assert "super-secret-key" not in repr(cred)
    assert cred.key_fingerprint and len(cred.key_fingerprint) == 16


@pytest.mark.unit
def test_incomplete_user_config_is_an_error_not_a_fallback():
    # Key present but no base_url: falling back to the platform would charge
    # the user for something they meant to pay for themselves.
    with pytest.raises(LLMCredentialError) as exc:
        resolve({"api_key": "sk-x"}, user_id="u1")
    assert "base_url" in str(exc.value)


@pytest.mark.unit
def test_anonymous_without_key_is_refused(monkeypatch):
    monkeypatch.setenv("TYPOMASTER_PLATFORM_LLM_API_KEY", "plat")
    monkeypatch.setenv("TYPOMASTER_PLATFORM_LLM_BASE_URL", "https://plat/v1")
    monkeypatch.setenv("TYPOMASTER_PLATFORM_LLM_MODEL", "pm")
    with pytest.raises(LLMCredentialError) as exc:
        resolve(None, user_id=None)
    assert "登录" in str(exc.value)


@pytest.mark.unit
def test_logged_in_without_key_uses_platform(monkeypatch):
    monkeypatch.setenv("TYPOMASTER_PLATFORM_LLM_API_KEY", "plat")
    monkeypatch.setenv("TYPOMASTER_PLATFORM_LLM_BASE_URL", "https://plat/v1")
    monkeypatch.setenv("TYPOMASTER_PLATFORM_LLM_MODEL", "pm")
    cred = resolve(None, user_id="u2")
    assert cred.is_platform
    assert cred.user_id == "u2"


ENV_NAMES = (
    "TYPOMASTER_PLATFORM_LLM_BASE_URL",
    "TYPOMASTER_PLATFORM_LLM_API_KEY",
    "TYPOMASTER_PLATFORM_LLM_MODEL",
    "ANTHROPIC_BASE_URL",
    "ANTHROPIC_AUTH_TOKEN",
    "ANTHROPIC_MODEL",
    "OPENAI_BASE_URL",
    "OPENAI_API_KEY",
    "OPENAI_MODEL",
)


@pytest.mark.unit
def test_platform_endpoint_and_model_have_code_defaults(monkeypatch):
    """A logged-in user who never pastes a key must still get a working chat.

    The gateway and model are code-level defaults, so an operator only has to
    supply the key (which is a secret and never lives in this repo).
    """
    for name in ENV_NAMES:
        monkeypatch.delenv(name, raising=False)
    platform = PlatformLLMConfig.from_env()
    assert platform.base_url == "https://claude-api.myaigchub.cn/v1"
    assert platform.model == "deepseek-v4.1-flash"
    # No key in the repo → not configured until the deployment injects one.
    assert platform.api_key == ""


@pytest.mark.unit
def test_platform_key_from_env_makes_it_configured(monkeypatch):
    for name in ENV_NAMES:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("TYPOMASTER_PLATFORM_LLM_API_KEY", "plat-key")
    platform = PlatformLLMConfig.from_env()
    assert platform.configured
    cred = resolve(None, user_id="u3", platform=platform)
    assert cred.is_platform
    assert cred.base_url == "https://claude-api.myaigchub.cn/v1"
    assert cred.model == "deepseek-v4.1-flash"


@pytest.mark.unit
def test_platform_defaults_are_overridable_by_env(monkeypatch):
    monkeypatch.setenv("TYPOMASTER_PLATFORM_LLM_BASE_URL", "https://self/v1")
    monkeypatch.setenv("TYPOMASTER_PLATFORM_LLM_API_KEY", "own-key")
    monkeypatch.setenv("TYPOMASTER_PLATFORM_LLM_MODEL", "own-model")
    platform = PlatformLLMConfig.from_env()
    assert (platform.base_url, platform.api_key, platform.model) == (
        "https://self/v1",
        "own-key",
        "own-model",
    )


@pytest.mark.unit
def test_platform_credential_repr_never_leaks_key(monkeypatch):
    monkeypatch.setenv("TYPOMASTER_PLATFORM_LLM_API_KEY", "plat-secret-key")
    platform = PlatformLLMConfig.from_env()
    cred = resolve(None, user_id="u4", platform=platform)
    assert "plat-secret-key" not in repr(cred)
    assert cred.key_fingerprint and len(cred.key_fingerprint) == 16


@pytest.mark.unit
def test_price_book_is_parsed(monkeypatch):
    monkeypatch.setenv(
        "TYPOMASTER_PLATFORM_LLM_PRICING", "a:0.5:1.5;b:1:3;malformed"
    )
    platform = PlatformLLMConfig.from_env()
    assert platform.pricing["a"] == {
        "input_per_million": 0.5,
        "output_per_million": 1.5,
    }
    assert "malformed" not in platform.pricing
