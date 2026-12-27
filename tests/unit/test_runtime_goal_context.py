import pytest


@pytest.mark.asyncio
async def test_claude_chat_request_config_reaches_goal_planner(monkeypatch):
    """The SDK tool path must use the request's LLM config, not model input."""
    from app.agent import runtime as runtime_module

    # tests/conftest.py injects a MagicMock for app.agent.runtime into
    # sys.modules, so TypeAgentRuntime here is not a class. Load the real
    # module under an alias first, then patch the real module's own globals
    # (patching through the mock would be a no-op on the instance).
    import importlib.util
    from pathlib import Path

    spec = importlib.util.spec_from_file_location(
        "app.agent._real_runtime",
        Path(__file__).resolve().parents[2] / "app" / "agent" / "runtime.py",
    )
    real_runtime = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(real_runtime)

    captured = {}

    class FakeLLM:
        is_enabled = True

    class FakePlanner:
        def __init__(self, github_client, llm_client=None):
            captured["llm"] = llm_client

        def plan(self, goal, limit, min_stars):
            return {"success": True, "mode": "goal_planning", "candidates": [],
                    "total_candidates": 0, "requires_confirmation": True}

    class FakeGitHub:
        def __init__(self, token=None):
            captured["github_token"] = token

    class FakeAgent:
        async def chat_stream(self, message, history, conversation_id="", llm_credential=None):
            # This simulates a tool (run by the agentic loop) invoking the
            # runtime while chat_stream's request-scoped context is active.
            await runtime.plan_github_goal("find a security bug")
            yield {"type": "message", "text": "planned"}

    def fake_from_request_config(config):
        captured["config"] = config
        return FakeLLM()

    monkeypatch.setattr(real_runtime.OpenAICompatibleResponsesClient,
                        "from_request_config", staticmethod(fake_from_request_config))
    monkeypatch.setattr("src.web3_typo_hunter.core.GoalPlanner", FakePlanner)
    monkeypatch.setattr("src.web3_typo_hunter.core.GitHubClient", FakeGitHub)

    runtime = object.__new__(real_runtime.TypeAgentRuntime)
    runtime._agent = FakeAgent()
    runtime._provider_config = real_runtime.AgentProviderConfig(provider="agentic")

    # A user-supplied config now also selects the endpoint/key for the loop, so
    # resolve() requires a complete one (base_url + model alongside the key).
    config = {
        "enabled": True,
        "model": "test",
        "api_key": "secret",
        "base_url": "https://provider.example/v1",
    }
    events = [event async for event in runtime.chat_stream("plan", [], llm_config=config)]

    assert events == [{"type": "message", "text": "planned"}]
    # The planner now gets a client built from the credential this request
    # resolved (api_key/base_url/model), rather than the raw user dict — the
    # credential is the single source of truth for which endpoint pays.
    assert captured["config"] == {
        "api_key": "secret",
        "base_url": "https://provider.example/v1",
        "model": "test",
    }
    assert isinstance(captured["llm"], FakeLLM)



def _load_real_runtime_module():
    import importlib.util
    from pathlib import Path

    spec = importlib.util.spec_from_file_location(
        "app.agent._real_runtime_for_warnings",
        Path(__file__).resolve().parents[2] / "app" / "agent" / "runtime.py",
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.asyncio
async def test_json_chat_keeps_the_reply_and_reports_the_turn_budget_as_a_warning():
    """The CLI's "Reached maximum number of turns" is a budget, not a fault.

    Live check 2026-12-27: the model answered, then the SDK's terminal result
    reported the turn budget; the JSON route treated it as an error and 500'd a
    reply that had actually been served. It must survive as a warning.
    """
    real_runtime = _load_real_runtime_module()

    class FakeAgent:
        provider_config = type("Cfg", (), {"provider": "agentic", "model": "m"})()

        async def chat_stream(self, message, history, conversation_id="", llm_credential=None):
            yield {"type": "message", "text": "这是回答"}
            yield {"type": "warning", "message": "本轮达到 agent 步数上限，回答可能不完整；如需继续，再发一条消息即可。"}

    runtime = object.__new__(real_runtime.TypeAgentRuntime)
    runtime._agent = FakeAgent()
    runtime._provider_config = real_runtime.AgentProviderConfig(provider="agentic")

    # A complete user config so resolve() picks BYOK (no platform env needed).
    result = await runtime.chat(
        "hi", [], llm_config={"api_key": "sk-test", "base_url": "https://x/v1", "model": "m"}
    )
    assert result["success"] is True
    assert result["reply"] == "这是回答"
    assert "步数上限" in result["warning"]


@pytest.mark.asyncio
async def test_json_chat_fails_loudly_on_a_quota_refusal():
    """A refusal is still an error, and the code survives to the route."""
    real_runtime = _load_real_runtime_module()

    class FakeAgent:
        provider_config = type("Cfg", (), {"provider": "agentic", "model": "m"})()

        async def chat_stream(self, message, history, conversation_id="", llm_credential=None):
            yield {"type": "error", "code": "llm_quota", "message": "额度用完"}
            yield {}  # pragma: no cover

    runtime = object.__new__(real_runtime.TypeAgentRuntime)
    runtime._agent = FakeAgent()
    runtime._provider_config = real_runtime.AgentProviderConfig(provider="agentic")

    result = await runtime.chat(
        "hi", [], llm_config={"api_key": "sk-test", "base_url": "https://x/v1", "model": "m"}
    )
    assert result["success"] is False
    assert result["code"] == "llm_quota"
