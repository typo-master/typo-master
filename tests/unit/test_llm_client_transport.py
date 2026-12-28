"""
Transport-level behaviour of the OpenAI-compatible client.

A live check against the real gateway (deepseek-v4.1-flash, 2026-12-28) found
``health_check`` reporting "No text output found in response" on a perfectly
healthy endpoint: reasoning models spend the start of the budget on
``reasoning_content`` and only then emit ``content``, so the old 10-token
budget ended at ``finish_reason=length`` with an empty message. The error also
never said why, which made an "is the API working?" question unanswerable
without digging into the raw payload.
"""

from unittest.mock import patch

import pytest

from src.agent_framework.llm_client import (
    LLMClientConfig,
    OpenAICompatibleResponsesClient,
    _project_llm_config,
)

pytestmark = pytest.mark.unit


def _client(**overrides) -> OpenAICompatibleResponsesClient:
    values = dict(
        enabled=True,
        base_url="http://127.0.0.1:19080",
        api_key="sk-not-a-real-key",
        model="deepseek-v4.1-flash",
        timeout=5,
        max_output_tokens=300,
    )
    values.update(overrides)
    return OpenAICompatibleResponsesClient(LLMClientConfig(**values))


class _Resp:
    def __init__(self, payload, ok=True, status_code=200):
        self._payload = payload
        self.ok = ok
        self.status_code = status_code
        self.text = "error body" if not ok else ""
        self.encoding = None
        self.headers = {"content-type": "application/json"}

    def json(self):
        return self._payload


def _reasoning_only(finish_reason="length", content="", reasoning="thinking"):
    return {
        "model": "deepseek-v4.1-flash",
        "choices": [
            {
                "index": 0,
                "finish_reason": finish_reason,
                "message": {
                    "role": "assistant",
                    "content": content,
                    "reasoning_content": reasoning,
                },
            }
        ],
        "usage": {"prompt_tokens": 10, "completion_tokens": 8, "total_tokens": 18},
    }


def test_health_check_budget_survives_a_reasoning_preamble():
    """The health check must not starve itself at 10 tokens."""
    client = _client()
    with patch("requests.post", return_value=_Resp({
        "choices": [{"index": 0, "finish_reason": "stop",
                      "message": {"role": "assistant", "content": "OK"}}],
    })) as post:
        result = client.health_check()

    assert result["success"] is True
    assert result["response_text"] == "OK"
    sent = post.call_args.kwargs["json"]
    assert sent["max_tokens"] >= 128, "a reasoning model needs room before content"


def test_length_finish_reason_explains_the_budget():
    client = _client()
    with patch("requests.post", return_value=_Resp(_reasoning_only("length"))):
        result = client.generate_text("sys", "reply OK", max_output_tokens=10)

    assert result["success"] is False
    assert "token budget" in result["error"]
    assert "max_tokens=10" in result["error"]
    assert result["finish_reason"] == "length"


def test_empty_content_without_length_keeps_the_plain_error():
    """No diagnosis is invented when the budget was not the cause."""
    client = _client()
    payload = _reasoning_only("stop", content="")
    payload["choices"][0]["message"]["reasoning_content"] = ""
    with patch("requests.post", return_value=_Resp(payload)):
        result = client.generate_text("sys", "reply OK", max_output_tokens=300)

    assert result["success"] is False
    assert result["error"] == "No text output found in response"
    assert result["finish_reason"] == "stop"


def test_reasoning_fallback_is_only_for_an_empty_answer():
    """``reasoning_content`` must never silently replace a real answer."""
    payload = _reasoning_only("length", content="PONG", reasoning="thinking hard")
    assert OpenAICompatibleResponsesClient.extract_output_text(payload) == "PONG"
    payload["choices"][0]["message"]["content"] = ""
    # Still "", not the reasoning trace: the trace is the model's private
    # scratch pad, not an answer to show a user.
    assert OpenAICompatibleResponsesClient.extract_output_text(payload) == ""


def test_from_env_reads_config_yml(tmp_path):
    """``from_env`` (CLI agents) must see the endpoint documented in config.yml.

    ``llm-check`` used to answer "LLM is not configured" on a configured
    machine because ``from_env`` built the client from an empty dict.
    """
    (tmp_path / "config.yml").write_text(
        "llm:\n"
        "  enabled: true\n"
        "  base_url: http://127.0.0.1:19080\n"
        "  model: deepseek-v4.1-flash\n"
        "  api_key: sk-from-file\n",
        encoding="utf-8",
    )
    with patch("os.getcwd", return_value=str(tmp_path)):
        section = _project_llm_config(repo_root=tmp_path)

    # Shaped for ``from_config``, which reads ``config["llm"]``.
    assert section["llm"]["base_url"] == "http://127.0.0.1:19080"

    with patch("os.getcwd", return_value=str(tmp_path)):
        client = OpenAICompatibleResponsesClient.from_env()
    assert client.is_enabled is True
    assert client.config.model == "deepseek-v4.1-flash"
    assert client.config.api_key == "sk-from-file"


def test_from_env_environment_still_wins_over_the_file(tmp_path, monkeypatch):
    (tmp_path / "config.yml").write_text(
        "llm:\n  base_url: http://file:19080\n  model: file-model\n  api_key: sk-file\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("OPENAI_BASE_URL", "http://env:19080")
    monkeypatch.setenv("OPENAI_MODEL", "env-model")
    with patch("os.getcwd", return_value=str(tmp_path)):
        client = OpenAICompatibleResponsesClient.from_env()

    assert client.config.base_url == "http://env:19080"
    assert client.config.model == "env-model"


def test_an_empty_openai_key_falls_through_to_the_platform(monkeypatch, tmp_path):
    """A shipped ``OPENAI_API_KEY=`` must not blank out the platform gateway.

    ``typomaster.env`` carries that empty line (plus an unreachable
    ``OPENAI_BASE_URL``), and production answered "LLM client is not
    configured" on 2026-12-29 although ``TYPOMASTER_PLATFORM_LLM_API_KEY``
    was set. An empty value now counts as "not set".
    """
    _clear_llm_env(monkeypatch)
    monkeypatch.setenv("OPENAI_API_KEY", "")
    monkeypatch.setenv("TYPOMASTER_PLATFORM_LLM_BASE_URL", "https://claude-api.example.org/v1")
    monkeypatch.setenv("TYPOMASTER_PLATFORM_LLM_API_KEY", "sk-platform-only")
    monkeypatch.setenv("TYPOMASTER_PLATFORM_LLM_MODEL", "deepseek-v4.1-flash")
    _patch_file_lookup(monkeypatch)
    client = OpenAICompatibleResponsesClient.from_env()
    assert client.is_enabled
    assert client.config.api_key == "sk-platform-only"
    assert client.config.base_url == "https://claude-api.example.org/v1"


def test_a_dead_loopback_openai_url_does_not_beat_the_platform(monkeypatch):
    """``OPENAI_BASE_URL=http://127.0.0.1:19080`` is a leftover, not a choice.

    Production had it in ``typomaster.env`` while no gateway ran there, so the
    platform key went to a refused port. A loopback OPENAI base is ignored
    when the platform's own base is remote (the real gateway).
    """
    _clear_llm_env(monkeypatch)
    monkeypatch.setenv("OPENAI_API_KEY", "sk-should-not-be-used")
    monkeypatch.setenv("OPENAI_BASE_URL", "http://127.0.0.1:19080")
    monkeypatch.setenv("TYPOMASTER_PLATFORM_LLM_BASE_URL", "https://claude-api.example.org/v1")
    monkeypatch.setenv("TYPOMASTER_PLATFORM_LLM_API_KEY", "sk-platform-only")
    monkeypatch.setenv("TYPOMASTER_PLATFORM_LLM_MODEL", "deepseek-v4.1-flash")
    _patch_file_lookup(monkeypatch)
    client = OpenAICompatibleResponsesClient.from_env()
    assert client.config.base_url == "https://claude-api.example.org/v1"
    assert client.config.api_key == "sk-should-not-be-used"  # explicit key still wins


def test_a_local_platform_gateway_still_wins_over_a_local_openai_url(monkeypatch):
    """Two loopback endpoints mean the operator is running a local gateway."""
    _clear_llm_env(monkeypatch)
    monkeypatch.setenv("OPENAI_BASE_URL", "http://127.0.0.1:19080")
    monkeypatch.setenv("TYPOMASTER_PLATFORM_LLM_BASE_URL", "http://127.0.0.1:19081/v1")
    monkeypatch.setenv("TYPOMASTER_PLATFORM_LLM_API_KEY", "sk-platform-only")
    monkeypatch.setenv("TYPOMASTER_PLATFORM_LLM_MODEL", "deepseek-v4.1-flash")
    _patch_file_lookup(monkeypatch)
    client = OpenAICompatibleResponsesClient.from_env()
    assert client.config.base_url == "http://127.0.0.1:19080"


def test_missing_config_file_is_not_an_error(tmp_path):
    with patch("os.getcwd", return_value=str(tmp_path)):
        assert _project_llm_config(repo_root=tmp_path) == {}


def _isolate(monkeypatch):
    """Detach ``from_env`` from anything configured on this host or checkout.

    Two things reach it besides this test: the checkout's own ``config.yml``
    (read through ``_project_llm_config``) and ``OPENAI_*`` in ``os.environ``
    (something in the suite's import path puts them there). With those gone,
    only what this test sets remains visible, so the assertion is about the
    code under test rather than about the developer's machine.
    """
    _patch_file_lookup(monkeypatch)
    for key in ("OPENAI_API_KEY", "OPENAI_BASE_URL", "OPENAI_MODEL"):
        monkeypatch.delenv(key, raising=False)


def _patch_file_lookup(monkeypatch):
    """Silence config.yml for every copy of this module in play (auto-restored).

    ``from_env`` reads the globals of whichever copy defined it, and the
    suite re-imports ``src.agent_framework.*`` between tests, so patch both
    ``sys.modules`` and that copy. (Same reason as :func:`_isolate`, which
    cannot help here because it also drops the env this test needs.)
    """
    import src.agent_framework.llm_client as m

    monkeypatch.setattr(m, "_project_llm_config", lambda *a, **k: {})
    monkeypatch.setitem(
        OpenAICompatibleResponsesClient.from_env.__func__.__globals__,
        "_project_llm_config",
        lambda *a, **k: {},
    )


def _clear_llm_env(monkeypatch):
    for name in (
        "OPENAI_API_KEY",
        "OPENAI_BASE_URL",
        "OPENAI_MODEL",
        "ANTHROPIC_AUTH_TOKEN",
        "ANTHROPIC_BASE_URL",
        "ANTHROPIC_MODEL",
        "TYPOMASTER_PLATFORM_LLM_API_KEY",
        "TYPOMASTER_PLATFORM_LLM_BASE_URL",
        "TYPOMASTER_PLATFORM_LLM_MODEL",
    ):
        monkeypatch.delenv(name, raising=False)


def test_from_env_falls_back_to_the_platform_gateway(monkeypatch, tmp_path):
    """A host configured only with TYPOMASTER_PLATFORM_LLM_* must not read as unconfigured.

    Live on the production box (2026-12-29) ``from_env`` answered
    ``https://api.openai.com / gpt-5.4 / enabled: False`` while the platform
    gateway was serving chat on the same host: the CLI/tool layer never saw
    the credential that actually exists.
    """
    _clear_llm_env(monkeypatch)
    monkeypatch.setenv("TYPOMASTER_PLATFORM_LLM_BASE_URL", "https://claude-api.example.org/v1")
    monkeypatch.setenv("TYPOMASTER_PLATFORM_LLM_API_KEY", "sk-platform-only")
    monkeypatch.setenv("TYPOMASTER_PLATFORM_LLM_MODEL", "deepseek-v4.1-flash")
    # No config.yml in reach: patch the file lookup, which otherwise reads
    # the checkout's own config.yml and would hide the fallback under test.
    _isolate(monkeypatch)
    client = OpenAICompatibleResponsesClient.from_env()
    assert client.is_enabled
    assert client.config.base_url == "https://claude-api.example.org/v1"
    assert client.config.model == "deepseek-v4.1-flash"
    assert client.config.api_key == "sk-platform-only"


def test_from_env_without_any_credential_stays_disabled(monkeypatch, tmp_path):
    """No key anywhere → the honest "not configured", never a fake endpoint."""
    _clear_llm_env(monkeypatch)
    _isolate(monkeypatch)
    client = OpenAICompatibleResponsesClient.from_env()
    assert not client.is_enabled
    assert client.config.api_key is None


def test_an_explicit_openai_endpoint_still_beats_the_platform(monkeypatch, tmp_path):
    _clear_llm_env(monkeypatch)
    _isolate(monkeypatch)  # drops OPENAI_*, so it must run before the setenv calls
    monkeypatch.setenv("TYPOMASTER_PLATFORM_LLM_BASE_URL", "https://claude-api.example.org/v1")
    monkeypatch.setenv("TYPOMASTER_PLATFORM_LLM_API_KEY", "sk-platform-only")
    monkeypatch.setenv("TYPOMASTER_PLATFORM_LLM_MODEL", "deepseek-v4.1-flash")
    monkeypatch.setenv("OPENAI_BASE_URL", "https://my-own.example.net/v1")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-operator-own")
    monkeypatch.setenv("OPENAI_MODEL", "my-model")
    client = OpenAICompatibleResponsesClient.from_env()
    assert client.config.base_url == "https://my-own.example.net/v1"
    assert client.config.model == "my-model"
    assert client.config.api_key == "sk-operator-own"


