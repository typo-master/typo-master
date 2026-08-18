import pytest

from src.agent_framework.streaming import normalize_sdk_event, sse_serialize
from src.agent_framework.claude_sdk_runtime import ClaudeSdkRuntime, ClaudeSdkConfig


class _SpyRuntime:
    def __init__(self, output):
        self._output = output
        self.dispatched = []

    async def dispatch_tool(self, tool_name, input_data):
        self.dispatched.append((tool_name, input_data))
        return {"ok": True, "output": self._output}


@pytest.mark.unit
async def test_text_event_normalized():
    spy = _SpyRuntime(None)
    events = [e async for e in normalize_sdk_event({"type": "text_delta", "text": "hello"}, spy)]
    assert events == [{"type": "text_delta", "text": "hello"}]


@pytest.mark.unit
async def test_tool_use_dispatches_and_yields_result():
    spy = _SpyRuntime({"summary": "3 typos"})
    events = [e async for e in normalize_sdk_event(
        {"type": "tool_use", "tool": "run_typo_workflow", "input": {"owner": "o", "repo": "r"}, "id": "t1"},
        spy,
    )]
    assert events[0] == {"type": "tool_use", "tool": "run_typo_workflow", "input": {"owner": "o", "repo": "r"}, "id": "t1"}
    assert events[1]["type"] == "tool_result"
    assert events[1]["id"] == "t1"
    assert events[1]["output"] == {"summary": "3 typos"}
    assert events[1]["is_error"] is False
    assert spy.dispatched == [("run_typo_workflow", {"owner": "o", "repo": "r"})]


@pytest.mark.unit
async def test_error_event_passes_through():
    spy = _SpyRuntime(None)
    events = [e async for e in normalize_sdk_event({"type": "error", "message": "boom"}, spy)]
    assert events == [{"type": "error", "message": "boom"}]


@pytest.mark.unit
def test_sse_serialize_wraps_data_line():
    line = sse_serialize({"type": "text_delta", "text": "hi"})
    assert line.startswith("data: ")
    assert line.endswith("\n\n")
    assert '"text": "hi"' in line