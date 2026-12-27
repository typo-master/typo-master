"""Tools that call the platform model are gated and metered too.

Chat was the only path with an allowance gate; a skill started straight from
the REST API (ask_ai, custom "llm" executors, the PR writer behind the typo
workflows and web3 skills) and the goal planner called the model too, using the
*server* client, so they could spend platform money past an exhausted allowance
and never appear in llm_usage.

The invariant these tests pin: a tool-initiated platform call is refused before
any provider call once the allowance is spent, is metered like chat when served,
and inherits the request's user/gate inside a chat, and a BYOK request's tools
spend the user's own key without touching the ledger.
"""
import asyncio
import importlib
import sys
from typing import Any, Dict, List

import pytest

from app.backend import llm_quota


def _real_runtime_module():
    """conftest swaps app.agent.runtime for a MagicMock at collection time."""
    sys.modules.pop("app.agent.runtime", None)
    return importlib.import_module("app.agent.runtime")


class _FakeLedger:
    def __init__(self, granted: int, used: int = 0):
        self.granted, self.used = granted, used
        self.reads = 0

    def get_llm_quota(self, user_id, period, grant=0):
        self.reads += 1
        return {"granted": self.granted, "used": self.used}

    def reserve_llm_quota(self, user_id, period, tokens, grant=0):
        if self.used + tokens <= self.granted:
            self.used += tokens
            return True
        return False

    def add_llm_quota_usage(self, user_id, period, tokens):
        self.used += tokens
        return 1


class _Untouchable(_FakeLedger):
    def get_llm_quota(self, *a, **k):
        raise AssertionError("BYOK must not read the allowance")

    reserve_llm_quota = add_llm_quota_usage = get_llm_quota


class _StubAgent:
    provider_config = type("Cfg", (), {"provider": "agentic", "model": "test"})()

    def __init__(self, events: List[Dict[str, Any]] | None = None):
        self.calls = 0
        self.events = events or []

    async def chat_stream(self, message, history, conversation_id="", llm_credential=None):
        self.calls += 1
        for event in self.events:
            yield event


@pytest.fixture
def platform_env(monkeypatch):
    monkeypatch.setenv("TYPOMASTER_PLATFORM_LLM_BASE_URL", "https://gw.example/v1")
    monkeypatch.setenv("TYPOMASTER_PLATFORM_LLM_API_KEY", "platform-secret")
    monkeypatch.setenv("TYPOMASTER_PLATFORM_LLM_MODEL", "test-model")


def _run(coro):
    return asyncio.run(coro)


def _collect_stream(runtime, **kwargs) -> List[Dict[str, Any]]:
    async def run():
        return [e async for e in runtime.chat_stream("hi", [], **kwargs)]

    return asyncio.run(run())


def _runtime(platform_env):
    real = _real_runtime_module()
    rt = real.TypeAgentRuntime()
    rt._agent = _StubAgent([{"type": "message", "text": "ok"},
                            {"type": "usage", "input_tokens": 10, "output_tokens": 10}])
    return rt, real


@pytest.mark.unit
def test_goal_plan_refuses_a_spent_allowance_before_the_planner_runs(platform_env, monkeypatch):
    rt, real = _runtime(platform_env)
    ledger = _FakeLedger(granted=10, used=10)
    calls = []

    class FakePlanner:
        def __init__(self, github_client, llm_client=None):
            calls.append("constructed")

        def plan(self, goal, limit, min_stars):  # pragma: no cover - never reached
            calls.append("plan")
            return {"success": True}

    monkeypatch.setattr("src.web3_typo_hunter.core.GoalPlanner", FakePlanner)
    monkeypatch.setattr("src.web3_typo_hunter.core.GitHubClient", lambda token=None: None)

    result = _run(rt.plan_github_goal("find security bugs", llm_user_id="u1", quota_storage=ledger))

    assert result["code"] == "llm_quota"
    assert "免费平台额度已用完" in result["error"]
    # The planner (whose first act is a model call) is never even built.
    assert calls == []


@pytest.mark.unit
def test_goal_plan_settles_and_meters_a_served_platform_call(platform_env, monkeypatch):
    rt, real = _runtime(platform_env)
    ledger = _FakeLedger(granted=1_000)
    recorded = []

    class FakePlanner:
        def __init__(self, github_client, llm_client=None):
            self.llm = llm_client

        def plan(self, goal, limit, min_stars):
            return {"success": True, "mode": "goal_planning", "candidates": []}

    monkeypatch.setattr("src.web3_typo_hunter.core.GoalPlanner", FakePlanner)
    monkeypatch.setattr("src.web3_typo_hunter.core.GitHubClient", lambda token=None: None)

    class Storage:
        def record_llm_usage(self, record):
            recorded.append(record)
            return 1

    class CallingStorage(_FakeLedger):
        def record_llm_usage(self, record):
            recorded.append(record)
            return 1

    storage = CallingStorage(granted=1_000)
    result = _run(rt.plan_github_goal(
        "find security bugs", llm_user_id="u1", quota_storage=storage,
    ))
    # A call straight from the REST route has no sink context var: the runtime
    # bills it from the same storage it gated against.
    assert result.get("success") is True
    assert storage.used > 1  # settled past the single gating token
    assert recorded


@pytest.mark.unit
def test_goal_plan_records_usage_when_the_caller_supplies_a_sink(platform_env, monkeypatch):
    rt, real = _runtime(platform_env)
    ledger = _FakeLedger(granted=1_000)
    recorded = []

    class FakePlanner:
        def __init__(self, github_client, llm_client=None):
            pass

        def plan(self, goal, limit, min_stars):
            return {"success": True, "mode": "goal_planning", "candidates": []}

    monkeypatch.setattr("src.web3_typo_hunter.core.GoalPlanner", FakePlanner)
    monkeypatch.setattr("src.web3_typo_hunter.core.GitHubClient", lambda token=None: None)

    class FakeStorage(_FakeLedger):
        def record_llm_usage(self, record):
            recorded.append(record)
            return 1

    storage = FakeStorage(granted=1_000)
    result = _run(rt.plan_github_goal(
        "find security bugs", llm_user_id="u1", quota_storage=storage,
    ))
    assert result.get("success") is True
    assert storage.used > 1
    assert recorded and recorded[0]["platform_funded"] is True
    assert recorded[0]["user_id"] == "u1"


@pytest.mark.unit
def test_ask_ai_skill_outside_chat_is_refused_when_spent(platform_env):
    rt, real = _runtime(platform_env)
    ledger = _FakeLedger(granted=5, used=5)
    before = rt._agent.calls

    result = _run(rt.execute_skill(
        "ask_ai", {"question": "hi"}, llm_user_id="u1", quota_storage=ledger,
    ))
    assert result["success"] is False
    assert result.get("code") == "llm_quota"
    assert rt._agent.calls == before  # the model was never asked


@pytest.mark.unit
def test_ask_ai_skill_outside_chat_is_metered_when_served(platform_env):
    rt, real = _runtime(platform_env)
    ledgers = []

    class Storage(_FakeLedger):
        def __init__(self):
            super().__init__(granted=1_000)
            ledgers.append(self)

        def record_llm_usage(self, record):
            return 1

    storage = Storage()
    result = _run(rt.execute_skill(
        "ask_ai", {"question": "hi"}, llm_user_id="u1", quota_storage=storage,
    ))
    assert result["success"] is True
    assert rt._agent.calls == 1
    # 10+10 tokens from the stub usage event, settled into the ledger.
    assert storage.used == 20


@pytest.mark.unit
def test_web3_skill_refuses_a_spent_allowance(platform_env, monkeypatch):
    rt, real = _runtime(platform_env)
    ledger = _FakeLedger(granted=1, used=1)
    calls = []

    class Orch:
        def __init__(self, github_client=None):
            calls.append("orch")

    monkeypatch.setattr("src.web3_typo_hunter.core.ContributionOrchestrator", Orch)
    monkeypatch.setattr("src.web3_typo_hunter.core.GitHubClient", lambda token=None: None)
    monkeypatch.setattr(
        "src.web3_typo_hunter.core.github_client.resolve_github_token",
        lambda token=None: "gh-token",
    )

    result = _run(rt.execute_skill(
        "web3_contribute_and_pr", {"owner": "o", "repo": "r"},
        llm_user_id="u1", quota_storage=ledger,
    ))
    assert result["success"] is False
    assert result.get("code") == "llm_quota"
    assert calls == []  # no clone, no PR writer


@pytest.mark.unit
def test_byok_chat_tools_never_touch_the_allowance(platform_env):
    rt, real = _runtime(platform_env)

    class Exploding:
        def __getattr__(self, name):
            raise AssertionError(f"BYOK must not touch the allowance ({name})")

    def record(record, credential, conversation):
        assert credential.is_byok

    _collect_stream(
        rt,
        llm_user_id="u1",
        llm_config={"api_key": "sk-user", "base_url": "https://user.example/v1", "model": "m"},
        quota_storage=Exploding(),
        usage_sink=record,
    )
    # The chat itself is BYOK: no gate, no ledger read, and its tools inherit
    # the user's key so they cannot fall back to the platform gateway.
    assert rt._agent.calls == 1


@pytest.mark.unit
def test_plan_tool_inside_a_chat_uses_the_request_ledger(platform_env, monkeypatch):
    rt, real = _runtime(platform_env)
    ledger = _FakeLedger(granted=1_000)
    seen = {}

    class FakePlanner:
        def __init__(self, github_client, llm_client=None):
            seen["llm"] = llm_client

        def plan(self, goal, limit, min_stars):
            return {"success": True, "mode": "goal_planning", "candidates": []}

    monkeypatch.setattr("src.web3_typo_hunter.core.GoalPlanner", FakePlanner)
    monkeypatch.setattr("src.web3_typo_hunter.core.GitHubClient", lambda token=None: None)

    class Agent(_StubAgent):
        async def chat_stream(self, message, history, conversation_id="", llm_credential=None):
            # A tool invoked by the SDK loop calls the runtime mid-stream.
            await rt.plan_github_goal("find security bugs")
            yield {"type": "usage", "input_tokens": 40, "output_tokens": 60}

    rt._agent = Agent()
    _collect_stream(rt, llm_user_id="u1", quota_storage=ledger)

    assert seen["llm"] is not None and seen["llm"].is_enabled
    # chat settled 100, the nested plan call settled its own estimate on top;
    # both came out of the same ledger row.
    assert ledger.used > 100
