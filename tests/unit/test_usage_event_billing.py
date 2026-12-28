"""
Billing numbers the SDK transport reports to the allowance ledger.

A live run on 2026-12-29 (local instance, platform gateway
``http://192.168.1.83:19080``) caught two ways the ledger undercounted:
the first answer of a session reported ``input_tokens=0, output_tokens=0``
(the gateway put the truth in ``model_usage``), and a cached prompt reported
only ``input_tokens=137`` with ``cache_read_input_tokens=4096`` — the cached
prompt tokens were consumed but never charged. Both left the free allowance
settling at the reservation's single token while the platform really paid.
"""

from types import SimpleNamespace

import pytest

from src.agent_framework.claude_sdk_runtime import _usage_event

pytestmark = pytest.mark.unit


def _result(usage=None, model_usage=None, total_cost_usd=0.01):
    return SimpleNamespace(
        usage=usage,
        model_usage=model_usage,
        total_cost_usd=total_cost_usd,
        num_turns=1,
    )


def test_zero_usage_falls_back_to_model_usage_totals():
    raw = _result(
        usage={"input_tokens": 0, "output_tokens": 0,
               "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0},
        model_usage={"deepseek-v4.1-flash-eco": {"inputTokens": 4243, "outputTokens": 67}},
    )
    event = _usage_event(raw)
    assert event["input_tokens"] == 4243
    assert event["output_tokens"] == 67
    assert event["type"] == "usage"


def test_missing_usage_also_uses_model_usage():
    event = _usage_event(_result(usage={}, model_usage={"m": {"inputTokens": 10, "outputTokens": 5}}))
    assert (event["input_tokens"], event["output_tokens"]) == (10, 5)


def test_cache_reads_are_billed_as_prompt_tokens():
    raw = _result(
        usage={"input_tokens": 137, "output_tokens": 36,
               "cache_read_input_tokens": 4096, "cache_creation_input_tokens": 0}
    )
    event = _usage_event(raw)
    # A cached prompt is cheaper, not free: 137 fresh + 4,096 cached tokens.
    assert event["input_tokens"] == 137 + 4096
    assert event["cache_read_input_tokens"] == 4096
    assert event["output_tokens"] == 36


def test_nothing_to_bill_yields_no_usage_event():
    """No numbers anywhere means no event — never a zero "free call" event."""
    assert _usage_event(_result(usage={}, model_usage={"m": {"inputTokens": 0, "outputTokens": 0}})) is None


def test_model_usage_sums_across_models():
    event = _usage_event(_result(usage={}, model_usage={
        "a": {"inputTokens": 10, "outputTokens": 3},
        "b": {"inputTokens": 5, "outputTokens": 2},
    }))
    assert (event["input_tokens"], event["output_tokens"]) == (15, 5)
