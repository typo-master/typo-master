"""The allowance gate in the streaming chat path.

A platform-funded request must be refused *before* the agent is called once the
monthly free tokens are spent, and a served request must settle its real usage.
A bring-your-own-key request never touches the allowance.
"""
import asyncio
from typing import Any, Dict, List

import pytest

from app.backend import llm_quota


def _real_runtime_class():
    """conftest swaps app.agent.runtime for a MagicMock at collection time; this
    test needs the real chat_stream, so import it past that stub."""
    import importlib
    import sys

    sys.modules.pop("app.agent.runtime", None)
    return importlib.import_module("app.agent.runtime").TypeAgentRuntime


def _collect(runtime, **kwargs) -> List[Dict[str, Any]]:
    async def run():
        return [e async for e in runtime.chat_stream("hi", [], **kwargs)]

    return asyncio.run(run())


class _StubAgent:
    """Stand-in for TypoMasterAgent: records whether it was invoked."""

    provider_config = type("Cfg", (), {"provider": "agentic", "model": "test"})()

    def __init__(self):
        self.calls = 0
        self.events: List[Dict[str, Any]] = []

    async def chat_stream(self, message, history, conversation_id="", llm_credential=None):
        self.calls += 1
        for event in self.events:
            yield event


class _FakeLedger:
    def __init__(self, granted: int, used: int = 0):
        self.granted, self.used = granted, used

    def get_llm_quota(self, user_id, period, grant=0):
        return {"granted": self.granted, "used": self.used}

    def reserve_llm_quota(self, user_id, period, tokens, grant=0):
        if self.used + tokens <= self.granted:
            self.used += tokens
            return True
        return False

    def add_llm_quota_usage(self, user_id, period, tokens):
        self.used += tokens
        return 1


@pytest.fixture
def runtime(monkeypatch):
    monkeypatch.setenv("TYPOMASTER_PLATFORM_LLM_BASE_URL", "https://gw.example/v1")
    monkeypatch.setenv("TYPOMASTER_PLATFORM_LLM_API_KEY", "platform-secret")
    monkeypatch.setenv("TYPOMASTER_PLATFORM_LLM_MODEL", "test-model")
    rt = _real_runtime_class()()
    stub = _StubAgent()
    stub.events = [
        {"type": "text_delta", "text": "hello"},
        {"type": "usage", "input_tokens": 40, "output_tokens": 60},
    ]
    rt._agent = stub
    return rt, stub


@pytest.mark.unit
def test_exhausted_allowance_refuses_before_calling_the_agent(runtime):
    rt, stub = runtime
    ledger = _FakeLedger(granted=10, used=10)
    events = _collect(rt, llm_user_id="u1", quota_storage=ledger)
    assert stub.calls == 0
    assert events == [
        {
            "type": "error",
            "code": "llm_quota",
            "message": llm_quota.refusal_message({"granted": 10, "used": 10}),
            "quota": {"granted": 10, "used": 10, "remaining": 0,
                      "exhausted": True, "percent_used": 100.0},
            # The chat panel renders its "add your own key" button from this.
            "next_step": {
                "action": "configure_own_key",
                "path": llm_quota.SETTINGS_PATH,
                "fields": ["API 地址", "模型名称", "API Key"],
            },
        }
    ]
    refusal = events[0]["message"]
    # The refusal must name both ways out, not just say "quota exhausted".
    assert "设置 → 模型" in refusal and "API Key" in refusal
    assert "下个月 1 号" in refusal
    assert llm_quota.is_quota_refusal("llm_quota", refusal)
    assert "免费平台额度已用完" in refusal


@pytest.mark.unit
def test_served_request_settles_the_real_total_into_the_usage_event(runtime):
    rt, stub = runtime
    ledger = _FakeLedger(granted=1_000)
    events = _collect(rt, llm_user_id="u1", quota_storage=ledger)
    assert stub.calls == 1
    text_event, usage_event = events
    assert text_event == {"type": "text_delta", "text": "hello"}
    assert usage_event["quota"] == {
        "granted": 1_000, "used": 100, "remaining": 900,
        "exhausted": False, "percent_used": 10.0,
    }
    assert ledger.used == 100


@pytest.mark.unit
def test_byok_never_touches_the_allowance(runtime):
    rt, stub = runtime

    class _Untouchable(_FakeLedger):
        def get_llm_quota(self, *a, **k):
            raise AssertionError("BYOK must not read the allowance")

        reserve_llm_quota = add_llm_quota_usage = get_llm_quota

    events = _collect(
        rt,
        llm_user_id="u1",
        quota_storage=_Untouchable(0),
        llm_config={"api_key": "sk-user", "base_url": "https://user.example/v1", "model": "m"},
    )
    assert stub.calls == 1
    assert "quota" not in events[-1]
    assert events[-1]["billing"] == {"source": "byok", "metered": False}


@pytest.mark.unit
def test_platform_request_records_usage_through_the_sink(runtime):
    rt, stub = runtime
    recorded = []
    events = _collect(
        rt, llm_user_id="u1", quota_storage=_FakeLedger(granted=1_000),
        usage_sink=lambda record, credential, conversation: recorded.append(record),
    )
    assert len(recorded) == 1
    assert recorded[0]["total_tokens"] == 100
    assert recorded[0]["user_id"] == "u1"
    assert recorded[0]["platform_funded"] is True
    assert events[-1]["billing"]["metered"] is True
