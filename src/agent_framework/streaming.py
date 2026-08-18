"""
Streaming normalization: convert SDK-internal events into a canonical
event dict shape, and synthesize tool_result events by dispatching to
registered handlers on the ClaudeSdkRuntime.

Canonical event types:
  text_delta | tool_use | tool_result | message | error
"""
import json
from typing import Any, AsyncIterator, Dict

from .logger import get_logger

logger = get_logger(__name__)


async def normalize_sdk_event(raw_event: Any, sdk_runtime) -> AsyncIterator[Dict[str, Any]]:
    """
    Yield zero or more canonical events for one SDK raw event.

    SDK event shapes vary across versions; this function inspects duck-typed
    attributes (.type / .tool_name / .input / .text) and falls back to dict
    keys. When a tool_use is detected, it dispatches the tool and yields a
    matching tool_result so the frontend can render the step outcome.
    """
    ev = _coerce_dict(raw_event)
    ev_type = str(ev.get("type", "")).lower()

    if ev_type in ("text", "text_delta", "assistant_text"):
        text = ev.get("text") or ev.get("delta") or ""
        if text:
            yield {"type": "text_delta", "text": text}
        return

    if ev_type in ("tool_use", "tool_call"):
        tool_name = ev.get("tool") or ev.get("tool_name") or ev.get("name") or ""
        tool_input = ev.get("input") or ev.get("arguments") or {}
        tool_id = ev.get("id") or ev.get("tool_use_id") or ""
        yield {"type": "tool_use", "tool": tool_name, "input": tool_input, "id": tool_id}
        # Dispatch and synthesize the result so the UI shows outcome immediately.
        dispatch = await sdk_runtime.dispatch_tool(tool_name, tool_input)
        yield {
            "type": "tool_result",
            "id": tool_id,
            "tool": tool_name,
            "output": dispatch.get("output"),
            "is_error": not dispatch.get("ok", False),
            "error": dispatch.get("error"),
        }
        return

    if ev_type in ("message", "result", "final"):
        text = ev.get("text") or ev.get("content") or ""
        if text:
            yield {"type": "message", "text": text}
        return

    if ev_type in ("error",):
        yield {"type": "error", "message": ev.get("message") or ev.get("error") or "unknown error"}
        return

    # Unknown event types are ignored, not errored — keeps forward-compat.
    return


def _coerce_dict(raw_event: Any) -> Dict[str, Any]:
    if isinstance(raw_event, dict):
        return raw_event
    if hasattr(raw_event, "model_dump"):  # pydantic
        return raw_event.model_dump()
    return {k: getattr(raw_event, k) for k in dir(raw_event) if not k.startswith("_")}


def sse_serialize(event: Dict[str, Any]) -> str:
    """Serialize one canonical event as an SSE `data:` line."""
    payload = json.dumps(event, ensure_ascii=False, default=str)
    return f"data: {payload}\n\n"