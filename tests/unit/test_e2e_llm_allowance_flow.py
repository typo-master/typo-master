"""The allowance end-to-end script's own machinery, plus one real run of it.

``scripts/llm_allowance_e2e.py`` is the acceptance check for the free
platform-token allowance. This module pins down the parts that must not drift
quietly — the result book, the SSE parser, the in-memory ledger's rule — and
then runs the script itself as a subprocess and asserts the checklist passes.
That last test is the one that proves "one command, all green".
"""
from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "llm_allowance_e2e.py"


def _load_script_module():
    """Import the script by path; it is an entrypoint, not a package module."""
    spec = importlib.util.spec_from_file_location("llm_allowance_e2e", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def e2e_module():
    return _load_script_module()


@pytest.mark.unit
class TestResultBook:
    def test_report_marks_every_step_and_counts_passes(self, e2e_module):
        result = e2e_module.Result()
        result.add(1, "额度已发放", True, "granted=100")
        result.add(2, "聊天被服务", False, "status=500")

        report = result.report()

        assert "[PASS] 1. 额度已发放 — granted=100" in report
        assert "[FAIL] 2. 聊天被服务 — status=500" in report
        assert "1/2 steps passed" in report
        assert result.passed is False

    def test_passed_requires_every_row(self, e2e_module):
        result = e2e_module.Result()
        result.add(1, "a", True)
        assert result.passed is True
        result.add(2, "b", False, "why")
        assert result.passed is False

    def test_ok_is_normalised_to_status(self, e2e_module):
        result = e2e_module.Result()
        result.add(1, "a", "truthy")
        assert result.rows[0]["status"] == "PASS"

    def test_skip_is_not_a_failure_but_is_counted(self, e2e_module):
        # A live run cannot script the allowance; unexercised steps are SKIP.
        result = e2e_module.Result()
        result.add(1, "额度已发放", True)
        result.add(2, "BYOK 未记账", None, "no BYOK endpoint supplied")
        assert result.passed is True
        assert "[SKIP] 2." in result.report()
        assert "1 步因缺少" in result.report()


@pytest.mark.unit
class TestSseParsing:
    def test_parses_data_lines_and_skips_noise(self, e2e_module):
        body = "\n".join(
            [
                "event: message",
                'data: {"type": "text_delta", "text": "hi"}',
                "",
                ": keep-alive comment",
                "data: [DONE]",
                "data: not-json",
                "",
                'data:{"type": "usage", "input_tokens": 1}',
            ]
        )
        events = e2e_module._sse_events(body)
        assert events == [
            {"type": "text_delta", "text": "hi"},
            {"type": "usage", "input_tokens": 1},
        ]

    def test_quota_helper_tolerates_shapes(self, e2e_module):
        assert e2e_module._quota_of({"quota": {"used": 3}}) == {"used": 3}
        assert e2e_module._quota_of({"quota": None}) is None
        assert e2e_module._quota_of({"detail": "x"}) is None
        assert e2e_module._quota_of("nope") is None


@pytest.mark.unit
class TestInMemoryLedger:
    """The mock must enforce the production rule, or the flow proves nothing."""

    def test_reservation_cannot_overspend_the_last_token(self, e2e_module):
        ledger = e2e_module.InMemoryLedger(grant=2)
        assert ledger.reserve_llm_quota("u", ledger.period, 1, 2) is True
        assert ledger.reserve_llm_quota("u", ledger.period, 1, 2) is True
        # The last token is already claimed, so a third request is refused.
        assert ledger.reserve_llm_quota("u", ledger.period, 1, 2) is False
        assert ledger.used == 2

    def test_exhaust_then_restore_drives_the_refusal(self, e2e_module):
        ledger = e2e_module.InMemoryLedger(grant=100)
        ledger.exhaust()
        assert ledger.reserve_llm_quota("u", ledger.period, 1, 100) is False
        ledger.restore(grant=200)
        assert ledger.reserve_llm_quota("u", ledger.period, 1, 200) is True

    def test_only_platform_funded_usage_is_recorded(self, e2e_module):
        ledger = e2e_module.InMemoryLedger(grant=100)
        assert ledger.record_llm_usage({"user_id": "u", "total_tokens": 7, "platform_funded": False}) == 0
        ledger.record_llm_usage({"user_id": "u", "total_tokens": 7, "platform_funded": True})
        assert ledger.llm_usage_summary("u")["total_tokens"] == 7

    def test_append_to_unknown_conversation_raises_the_backend_error(self, e2e_module):
        ledger = e2e_module.InMemoryLedger(grant=1)
        ledger.create_conversation("c1", "now")
        ledger.append_message("c1", "user", "hi", "now")
        assert ledger.get_conversation_messages("c1")[0]["content"] == "hi"
        with pytest.raises(Exception):
            ledger.append_message("missing", "user", "hi", "now")


@pytest.mark.unit
class TestStubAgent:
    def test_emits_reply_and_usage(self, e2e_module):
        import asyncio

        stub = e2e_module.StubAgent()

        async def collect():
            return [e async for e in stub.chat_stream("hi", [])]

        events = asyncio.run(collect())
        kinds = [e["type"] for e in events]
        assert kinds == ["text_delta", "message", "usage"]
        assert events[-1]["input_tokens"] == e2e_module.StubAgent.input_tokens
        assert stub.calls == 1


@pytest.mark.unit
def test_one_command_runs_the_whole_flow_green():
    """The acceptance test: a clean subprocess, one command, all steps PASS."""
    env = {
        key: value
        for key, value in os.environ.items()
        if key not in {"TYPOMASTER_FREE_MONTHLY_TOKENS"}  # let the script decide
    }
    proc = subprocess.run(
        [sys.executable, str(SCRIPT), "--json"],
        capture_output=True,
        text=True,
        cwd=str(ROOT),
        env=env,
        timeout=180,
    )

    assert proc.returncode == 0, proc.stdout[-2000:] + proc.stderr[-2000:]
    payload = json.loads(proc.stdout)
    assert payload["passed"] is True
    steps = payload["steps"]
    assert {row["step"] for row in steps} >= {1, 2, 3, 4, 5, 6, 7, 8}
    assert all(row["status"] == "PASS" for row in steps), steps

    # The BYOK key is a stand-in secret: it must never be printed.
    joined = proc.stdout + proc.stderr
    assert "sk-e2e-not-a-real-key" not in joined


@pytest.mark.unit
def test_live_mode_refuses_to_run_without_a_token(monkeypatch):
    monkeypatch.delenv("TYPOMASTER_E2E_JWT", raising=False)
    proc = subprocess.run(
        [sys.executable, str(SCRIPT), "--base-url", "http://127.0.0.1:1"],
        capture_output=True,
        text=True,
        cwd=str(ROOT),
        timeout=60,
    )
    assert proc.returncode == 2
    # It says what is missing without echoing anything secret.
    assert "TYPOMASTER_E2E_JWT is required" in proc.stderr
    assert "JWT length: 0" in proc.stderr
