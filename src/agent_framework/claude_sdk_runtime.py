"""
Claude Agent SDK runtime — embeds the SDK as the agent orchestration base.

Wraps `claude_agent_sdk.query()` so the product backend can drive an agentic
loop (streaming text + tool calls) without reimplementing the loop ourselves.

Tool registration uses the SDK's native `sdk.tool()` decorator + `create_sdk_mcp_server()`
to expose Python callables as MCP tools to the Claude Code CLI.
"""
from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Any, AsyncIterator, Dict, List, Optional

import claude_agent_sdk as sdk
from claude_agent_sdk.types import (
    AssistantMessage,
    ClaudeAgentOptions,
    McpSdkServerConfig,
    StreamEvent,
    TextBlock,
    ToolResultBlock,
    ToolUseBlock,
)

from .logger import get_logger

logger = get_logger(__name__)


@dataclass
class ClaudeSdkConfig:
    """Configuration for the Claude Agent SDK runtime."""

    enabled: bool = False
    model: str = ""
    max_turns: int = 3
    allow_tools: bool = True
    permission_mode: str = "default"

    @classmethod
    def from_config(cls, config: Dict[str, Any]) -> "ClaudeSdkConfig":
        agent_cfg = (config or {}).get("agent", {}) or {}
        sdk_cfg = agent_cfg.get("claude_sdk", {}) or {}
        provider = str(agent_cfg.get("provider", "legacy")).strip().lower()

        model = str(sdk_cfg.get("model", "") or "").strip()
        if not model:
            model = os.getenv("ANTHROPIC_MODEL", "")

        max_turns = int(sdk_cfg.get("max_turns", 3) or 3)
        api_key = os.getenv("ANTHROPIC_API_KEY", "")

        # Enabled only when provider=claude_sdk (key optional because CLI may use OAuth).
        enabled = provider == "claude_sdk"
        return cls(
            enabled=enabled,
            model=model,
            max_turns=max_turns,
            allow_tools=bool(sdk_cfg.get("allow_tools", True)),
            permission_mode=str(
                sdk_cfg.get("permission_mode", "default")
            ),
        )


class ClaudeSdkRuntime:
    """
    Bridges the Claude Agent SDK to Typo Master's tool layer.

    `query_stream()` yields normalized event dicts (see canonical schema in
    streaming.py) so the backend SSE route can push them to the frontend
    without knowing SDK-internal types.
    """

    def __init__(self, config: ClaudeSdkConfig):
        self.config = config
        self._tools: List[Dict[str, Any]] = []
        self._tool_handlers: Dict[str, Any] = {}

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def is_enabled(self) -> bool:
        return self.config.enabled

    def register_tool(self, name: str, schema: Dict[str, Any], handler: Any) -> None:
        """Register a Python callable the SDK loop may invoke."""
        self._tools.append({"name": name, **schema})
        self._tool_handlers[name] = handler

    async def query_stream(
        self,
        message: str,
        history: List[Dict[str, str]],
        system_prompt: str,
    ) -> AsyncIterator[Dict[str, Any]]:
        """
        Drive the SDK agentic loop, yielding normalized events.

        Yields events of shape:
          {"type": "text_delta", "text": str}
          {"type": "tool_use", "tool": str, "input": dict, "id": str}
          {"type": "tool_result", "id": str, "output": Any, "is_error": bool}
          {"type": "message", "text": str}
          {"type": "error", "message": str}
        """
        if not self.is_enabled():
            yield {"type": "error", "message": "Claude SDK runtime is not enabled"}
            return

        prompt_text = self._build_prompt(message, history)
        options = self._build_options(system_prompt)

        try:
            async for raw in sdk.query(prompt=prompt_text, options=options):
                # Normalize each yielded SDK message/event into canonical events.
                async for event in self._normalize(raw):
                    yield event
        except Exception as exc:
            logger.exception("Claude SDK query failed")
            yield {"type": "error", "message": f"SDK query failed: {exc}"}

    async def dispatch_tool(self, tool_name: str, input_data: Dict[str, Any]) -> Dict[str, Any]:
        """Invoke a registered handler (fallback path when SDK loop is bypassed)."""
        handler = self._tool_handlers.get(tool_name)
        if handler is None:
            return {"ok": False, "error": f"unknown tool: {tool_name}"}
        try:
            result = handler(input_data)
            if hasattr(result, "__await__"):
                result = await result
            return {"ok": True, "output": result}
        except Exception as exc:
            logger.exception("tool %s failed", tool_name)
            return {"ok": False, "error": str(exc)}

    # ------------------------------------------------------------------
    # Private helpers
    # ------------------------------------------------------------------

    def _build_prompt(self, message: str, history: List[Dict[str, str]]) -> str:
        """Build a single prompt string from conversation history."""
        lines: List[str] = []
        for item in history[-20:]:
            role = item.get("role", "user")
            content = (item.get("content") or "").strip()
            if not content:
                continue
            if role == "assistant":
                lines.append(f"Assistant: {content}")
            else:
                lines.append(f"User: {content}")
        lines.append(f"User: {message}")
        return "\n".join(lines)

    def _build_options(self, system_prompt: str) -> ClaudeAgentOptions:
        """Construct ClaudeAgentOptions with registered tools as MCP server."""
        mcp_servers: Optional[Dict[str, McpSdkServerConfig]] = None
        if self.config.allow_tools and self._tools:
            sdk_tools = self._wrap_handlers_as_sdk_tools()
            server_cfg = sdk.create_sdk_mcp_server(
                name="typo-master-tools",
                version="1.0.0",
                tools=sdk_tools,
            )
            mcp_servers = {"typo-master": server_cfg}

        options: Dict[str, Any] = {
            "system_prompt": system_prompt,
            "max_turns": self.config.max_turns,
            "permission_mode": self.config.permission_mode,
            "mcp_servers": mcp_servers,
        }
        if self.config.model:
            options["model"] = self.config.model

        return ClaudeAgentOptions(**options)

    def _wrap_handlers_as_sdk_tools(self) -> List[Any]:
        """Wrap registered handlers with sdk.tool() decorator for MCP registration."""
        wrapped: List[Any] = []
        for tool_def in self._tools:
            name = tool_def["name"]
            schema = tool_def
            handler = self._tool_handlers[name]

            @sdk.tool(  # type: ignore[misc]
                name=name,
                description=schema.get("description", ""),
                input_schema=schema.get("input_schema", {}),
            )
            async def _wrapped(params: Dict[str, Any], _handler=handler) -> Dict[str, Any]:
                return await self.dispatch_tool(name, params)

            wrapped.append(_wrapped)
        return wrapped

    async def _normalize(self, raw: Any) -> AsyncIterator[Dict[str, Any]]:
        """Convert one SDK message/event into zero or more canonical events."""
        # StreamEvent: has .event (dict) and optional .uuid/.session_id
        if isinstance(raw, StreamEvent):
            event_data = getattr(raw, "event", None)
            if isinstance(event_data, dict):
                ev_type = str(event_data.get("type", "")).lower()
                if ev_type in ("text", "text_delta", "assistant_text"):
                    text = event_data.get("text") or event_data.get("delta") or ""
                    if text:
                        yield {"type": "text_delta", "text": text}
                elif ev_type in ("tool_use", "tool_call"):
                    yield {
                        "type": "tool_use",
                        "tool": event_data.get("name") or event_data.get("tool") or "",
                        "input": event_data.get("input") or {},
                        "id": event_data.get("id") or getattr(raw, "uuid", ""),
                    }
                elif ev_type in ("error",):
                    yield {"type": "error", "message": event_data.get("message") or "unknown error"}
            return

        # AssistantMessage: .content is list[TextBlock | ToolUseBlock | ToolResultBlock]
        if isinstance(raw, AssistantMessage):
            content = getattr(raw, "content", None) or []
            text_parts: List[str] = []
            for block in content:
                if isinstance(block, TextBlock):
                    text = getattr(block, "text", "") or ""
                    if text:
                        text_parts.append(text)
                        yield {"type": "text_delta", "text": text}
                elif isinstance(block, ToolUseBlock):
                    yield {
                        "type": "tool_use",
                        "tool": getattr(block, "name", ""),
                        "input": getattr(block, "input", {}) or {},
                        "id": getattr(block, "id", ""),
                    }
                elif isinstance(block, ToolResultBlock):
                    raw_content = getattr(block, "content", "") or ""
                    # content may be str or list; normalize to serializable
                    if isinstance(raw_content, list):
                        try:
                            import json
                            raw_content = json.dumps(raw_content, ensure_ascii=False, default=str)
                        except Exception:
                            raw_content = str(raw_content)
                    yield {
                        "type": "tool_result",
                        "id": getattr(block, "tool_use_id", ""),
                        "output": raw_content,
                        "is_error": bool(getattr(block, "is_error", False)),
                    }
            if text_parts:
                yield {"type": "message", "text": "".join(text_parts)}
            return

        # ResultMessage: terminal state
        if isinstance(raw, sdk.ResultMessage):
            result = getattr(raw, "result", None)
            if isinstance(result, str) and result.strip():
                yield {"type": "message", "text": result.strip()}
            if getattr(raw, "is_error", False):
                yield {"type": "error", "message": getattr(raw, "stop_reason", "workflow error")}
            return

        # SystemMessage / UserMessage: ignore (no-op)
        if isinstance(raw, (sdk.SystemMessage, sdk.UserMessage)):
            return

        # Unknown: ignore for forward-compat
        return
