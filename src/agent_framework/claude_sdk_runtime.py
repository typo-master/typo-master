"""
Claude Agent SDK integration — a thin transport wrapper only.

The product agent is ``src/agents/typo_master_agent.py::TypoMasterAgent``,
which owns the loop, tool selection and system prompt. This module keeps the
low-level SDK concerns (config parsing, MCP tool-server construction, event
normalization) out of the agent class and available to integrations that
drive the SDK directly.
"""
from __future__ import annotations

import json
import os
from dataclasses import dataclass
from typing import Any, AsyncIterator, Dict, List, Optional

import claude_agent_sdk as sdk
from claude_agent_sdk.types import (
    AssistantMessage,
    ClaudeAgentOptions,
    McpSdkServerConfig,
    ServerToolResultBlock,
    ServerToolUseBlock,
    StreamEvent,
    TextBlock,
    ToolResultBlock,
    ToolUseBlock,
    UserMessage,
)

from .logger import get_logger

logger = get_logger(__name__)

MCP_SERVER_NAME = "typo-master"


def cli_base_url(configured: str) -> str:
    """Map a user-facing base URL to the one the CLI expects.

    The CLI appends ``/v1/messages`` itself, so it wants the *host* root
    (``ANTHROPIC_BASE_URL=https://host``). Users — and the platform default —
    configure OpenAI-style bases (``https://host/v1``); forwarding that verbatim
    makes the CLI call ``https://host/v1/v1/messages`` and the gateway answers
    a 404 that surfaces as "the selected model may not exist". Trim a trailing
    ``/v1`` so both shapes reach the same endpoint.
    """
    base = (configured or "").strip().rstrip("/")
    if base.endswith("/v1"):
        base = base[: -len("/v1")]
    return base


@dataclass
class ClaudeSdkConfig:
    """Configuration for the Claude Agent SDK transport."""

    enabled: bool = True
    model: str = ""
    max_turns: int = 8
    allow_tools: bool = True
    permission_mode: str = "default"
    # Anthropic-compatible endpoint + credential forwarded to the CLI
    # subprocess. Credentials stay in the project config / process env and are
    # never logged or shown to the model.
    api_base_url: str = ""
    api_key: str = ""

    @classmethod
    def from_config(cls, config: Dict[str, Any]) -> "ClaudeSdkConfig":
        agent_cfg = (config or {}).get("agent", {}) or {}
        sdk_cfg = agent_cfg.get("claude_sdk", {}) or {}
        llm_cfg = (config or {}).get("llm", {}) or {}
        provider = str(agent_cfg.get("provider") or agent_cfg.get("loop") or "agentic").strip().lower()
        # ``agentic`` is the canonical name; older configs used ``claude_sdk``.
        enabled = provider in {"agentic", "claude_sdk", "typo_master_agent"}
        base_url = (
            str(sdk_cfg.get("base_url", "") or "").strip()
            or str(llm_cfg.get("base_url", "") or "").strip()
            or os.getenv("ANTHROPIC_BASE_URL", "")
        )
        api_key = (
            str(sdk_cfg.get("api_key", "") or "").strip()
            or str(llm_cfg.get("api_key", "") or "").strip()
            or os.getenv("ANTHROPIC_AUTH_TOKEN", "")
            or os.getenv("ANTHROPIC_API_KEY", "")
        )
        # Prefer the project's configured model over the ambient ANTHROPIC_MODEL
        # so a dev shell's Claude Code model doesn't leak into the service.
        model = (
            str(sdk_cfg.get("model", "") or "").strip()
            or str(llm_cfg.get("model", "") or "").strip()
            or os.getenv("ANTHROPIC_MODEL", "")
        )
        return cls(
            enabled=enabled,
            model=model,
            max_turns=int(sdk_cfg.get("max_turns", 8) or 8),
            allow_tools=bool(sdk_cfg.get("allow_tools", True)),
            permission_mode=str(sdk_cfg.get("permission_mode", "default")),
            api_base_url=base_url,
            api_key=api_key,
        )


def build_mcp_server(
    sdk_tools: List[Any], name: str = MCP_SERVER_NAME
) -> McpSdkServerConfig:
    """Wrap already-decorated ``sdk.tool`` callables as an in-process MCP server."""
    return sdk.create_sdk_mcp_server(name=name, version="1.0.0", tools=sdk_tools)


def build_options(
    config: ClaudeSdkConfig,
    system_prompt: str,
    mcp_server: Optional[McpSdkServerConfig] = None,
) -> ClaudeAgentOptions:
    """
    Build ``ClaudeAgentOptions`` for the loop.

    The ``allowed_tools`` entry is required: under ``permission_mode="default"``
    a tool that is not explicitly allowed is *emitted* as ``tool_use`` but never
    executed by the CLI, and the loop stalls until ``max_turns``. MCP tools are
    addressed as ``mcp__<server>__<tool>``.

    Built-in CLI tools (Read/Glob/Grep/Bash) are disabled twice over:
      * ``tools=[]`` removes them from the model's tool list entirely, and
      * ``setting_sources=[]`` + ``strict_mcp_config`` stop the CLI from loading
        the machine's user/project settings and any ambient MCP servers.

    Before this was only a comment: ``allowed_tools`` listed the MCP tools but
    never turned the built-ins off, so the CLI's inherited environment plus the
    project's own ``.claude/`` settings made Bash/Read usable. A live check
    (2026-12-27) caught the model running ``ls``/``grep`` against the server's
    working tree. The loop's capabilities must be exactly the product's MCP
    tools.
    """
    mcp_servers = None
    allowed_tools: List[str] = []
    if config.allow_tools and mcp_server is not None:
        mcp_servers = {MCP_SERVER_NAME: mcp_server}
        allowed_tools.append(f"mcp__{MCP_SERVER_NAME}__*")

    options: Dict[str, Any] = {
        "system_prompt": system_prompt,
        "max_turns": config.max_turns,
        "permission_mode": config.permission_mode,
        "mcp_servers": mcp_servers,
        "allowed_tools": allowed_tools,
        "include_partial_messages": True,
        # No built-in tools, no user/project settings, no ambient MCP servers.
        "tools": [],
        "setting_sources": [],
        "strict_mcp_config": True,
    }
    if config.model:
        options["model"] = config.model
    # Point the CLI subprocess at an Anthropic-compatible endpoint. Without
    # this the CLI would rely on its own login state, which a service
    # (PM2/systemd) does not have.
    env: Dict[str, str] = {}
    if config.api_base_url:
        env["ANTHROPIC_BASE_URL"] = cli_base_url(config.api_base_url)
    if config.api_key:
        env["ANTHROPIC_AUTH_TOKEN"] = config.api_key
    if config.model:
        env["ANTHROPIC_MODEL"] = config.model
        # The CLI also runs side queries (session titles, compaction) with its
        # built-in small/opus model ids; on a gateway serving a single model
        # those come back "unrecognized_model" (0 tokens). Point every tier at
        # our model and skip the non-essential traffic entirely.
        env["ANTHROPIC_DEFAULT_HAIKU_MODEL"] = config.model
        env["ANTHROPIC_SMALL_FAST_MODEL"] = config.model
        env["CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC"] = "1"
    if env:
        options["env"] = env
    return ClaudeAgentOptions(**options)


class ClaudeSdkRuntime:
    """
    Low-level transport façade over ``claude_agent_sdk``.

    Prefer ``TypoMasterAgent`` for product chat; this class is kept for
    integrations/tests that need the raw loop with their own system prompt.
    """

    def __init__(self, config: ClaudeSdkConfig):
        self.config = config
        self._tools: List[Dict[str, Any]] = []
        self._tool_handlers: Dict[str, Any] = {}
        self._mcp_server: Optional[McpSdkServerConfig] = None

    def is_enabled(self) -> bool:
        return self.config.enabled

    def register_tool(self, name: str, schema: Dict[str, Any], handler: Any) -> None:
        """Register a Python callable the SDK loop may invoke."""
        self._tools.append({"name": name, **schema})
        self._tool_handlers[name] = handler

    async def dispatch_tool(self, tool_name: str, input_data: Dict[str, Any]) -> Dict[str, Any]:
        """Invoke a registered handler directly (bypassing the SDK loop)."""
        # The SDK names MCP tools ``mcp__<server>__<tool>``; accept both forms.
        short = tool_name.split("__")[-1] if "__" in tool_name else tool_name
        handler = self._tool_handlers.get(tool_name) or self._tool_handlers.get(short)
        if handler is None:
            return {"ok": False, "error": f"unknown tool: {tool_name}"}
        try:
            result = handler(input_data or {})
            if hasattr(result, "__await__"):
                result = await result
            return {"ok": True, "output": result}
        except Exception as exc:
            logger.exception("tool %s failed", tool_name)
            return {"ok": False, "error": str(exc)}

    def _wrap_handlers_as_sdk_tools(self) -> List[Any]:
        from .agent_tools import _wrap_single_tool

        return [
            _wrap_single_tool(
                tool_def["name"],
                {"description": tool_def.get("description", ""), "input_schema": tool_def.get("input_schema", {})},
                self._tool_handlers[tool_def["name"]],
            )
            for tool_def in self._tools
            if tool_def["name"] in self._tool_handlers
        ]

    def _build_options(self, system_prompt: str) -> ClaudeAgentOptions:
        sdk_tools = self._wrap_handlers_as_sdk_tools() if (self.config.allow_tools and self._tools) else []
        self._mcp_server = build_mcp_server(sdk_tools) if sdk_tools else None
        return build_options(self.config, system_prompt, self._mcp_server)

    async def query_stream(
        self,
        message: str,
        history: List[Dict[str, str]],
        system_prompt: str,
    ) -> AsyncIterator[Dict[str, Any]]:
        """Drive the raw SDK loop and yield canonical events (one-shot ``query``)."""
        if not self.is_enabled():
            yield {"type": "error", "message": "Claude SDK runtime is not enabled"}
            return

        prompt_text = self._build_prompt(message, history)
        options = self._build_options(system_prompt)
        try:
            async for raw in sdk.query(prompt=prompt_text, options=options):
                async for event in normalize_message(raw):
                    yield event
        except Exception as exc:
            logger.exception("Claude SDK query failed")
            yield {"type": "error", "message": f"SDK query failed: {exc}"}

    @staticmethod
    def _build_prompt(message: str, history: List[Dict[str, str]]) -> str:
        lines: List[str] = []
        for item in history[-20:]:
            content = (item.get("content") or "").strip()
            if not content:
                continue
            lines.append(f"{'Assistant' if item.get('role') == 'assistant' else 'User'}: {content}")
        lines.append(f"User: {message}")
        return "\n".join(lines)


def _json_text(result: Any) -> str:
    return json.dumps(result, ensure_ascii=False, default=str)


def _unwrap_tool_result(content: Any) -> str:
    """MCP tool results are a list of text blocks; join their text."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        texts = [
            block.get("text", "") for block in content
            if isinstance(block, dict) and block.get("type") == "text"
        ]
        if texts:
            return "".join(texts)
    return _json_text(content)


def _usage_event(raw: Any) -> Optional[Dict[str, Any]]:
    """Extract token usage from a ``ResultMessage`` into a canonical event.

    ``usage`` on the SDK result is the *cumulative* figure for the turn, and
    the CLI reports at most one result per turn, so it is the right number to
    bill. A gateway that omits it (some OpenAI-compatible ones answer only
    inside ``model_usage``) must not yield ``None``: that would quietly
    settle the allowance at the reservation's single token while the platform
    had really paid for thousands (seen live on 2026-12-29).
    """
    usage = getattr(raw, "usage", None)
    if not isinstance(usage, dict) or not usage:
        usage = _usage_from_model_usage(getattr(raw, "model_usage", None))
    input_tokens = int(usage.get("input_tokens") or 0)
    output_tokens = int(usage.get("output_tokens") or 0)
    cache_read = int(usage.get("cache_read_input_tokens") or 0)
    cache_write = int(usage.get("cache_creation_input_tokens") or 0)
    if not (input_tokens or output_tokens):
        # Some gateways answer with a zeroed ``usage`` and put the truth in
        # ``model_usage`` (live, 2026-12-29). Take the second opinion before
        # deciding the call was free.
        fallback = _usage_from_model_usage(getattr(raw, "model_usage", None))
        input_tokens += fallback["input_tokens"]
        output_tokens += fallback["output_tokens"]
    if not (input_tokens or output_tokens or cache_read or cache_write):
        # Nothing to bill; do not emit a zero usage event, which reads as
        # "the call was free".
        return None
    return {
        "type": "usage",
        # Prompt-side tokens = fresh input + cache reads + cache writes: all
        # of them are billed by the provider, so the allowance must count
        # them too (a cached reply is cheaper, not free).
        "input_tokens": input_tokens + cache_read + cache_write,
        "output_tokens": output_tokens,
        "cache_read_input_tokens": cache_read,
        "cache_creation_input_tokens": cache_write,
        "total_cost_usd": getattr(raw, "total_cost_usd", None),
        "num_turns": getattr(raw, "num_turns", None),
        "model_usage": getattr(raw, "model_usage", None),
    }


def _usage_from_model_usage(model_usage: Any) -> Dict[str, int]:
    """Sum ``model_usage`` (camelCase SDK shape) for a gateway that omits ``usage``."""
    totals = {"input_tokens": 0, "output_tokens": 0}
    if not isinstance(model_usage, dict):
        return totals
    for entry in model_usage.values():
        if not isinstance(entry, dict):
            continue
        totals["input_tokens"] += int(entry.get("inputTokens") or 0)
        totals["output_tokens"] += int(entry.get("outputTokens") or 0)
    return totals


async def normalize_message(raw: Any) -> AsyncIterator[Dict[str, Any]]:
    """
    Convert one SDK message into canonical events.

    - ``thinking`` blocks are skipped (no user-facing text).
    - ``tool_use`` becomes a ``tool_use`` event; its matching result arrives
      either as a ``ToolResultBlock`` inside a ``UserMessage`` or in a
      following ``tool_result`` block — we never synthesize a duplicate.
    - Tool names are shortened to the bare tool name for the UI
      (``mcp__typo-master__run_typo_workflow`` -> ``run_typo_workflow``).
    """
    if isinstance(raw, StreamEvent):
        data = getattr(raw, "event", None)
        if isinstance(data, dict):
            ev_type = str(data.get("type", "")).lower()
            if ev_type == "content_block_delta":
                delta = data.get("delta") or {}
                if isinstance(delta, dict) and delta.get("type") == "text_delta" and delta.get("text"):
                    yield {"type": "text_delta", "text": delta["text"]}
            elif ev_type == "content_block_start":
                # Tool use is emitted once, from the complete AssistantMessage:
                # the partial content_block_start carries an empty input, so
                # emitting it would duplicate the step with no arguments.
                return
            elif ev_type == "error":
                yield {"type": "error", "message": data.get("message") or data.get("error") or "unknown error"}
        return

    if isinstance(raw, AssistantMessage):
        text_parts: List[str] = []
        for block in getattr(raw, "content", None) or []:
            if isinstance(block, TextBlock):
                if block.text:
                    text_parts.append(block.text)
            elif isinstance(block, (ToolUseBlock, ServerToolUseBlock)):
                yield {
                    "type": "tool_use",
                    "tool": getattr(block, "name", ""),
                    "input": getattr(block, "input", {}) or {},
                    "id": getattr(block, "id", ""),
                }
            # ThinkingBlock / ToolResultBlock inside Assistant content: ignore.
        if text_parts:
            yield {"type": "message", "text": "".join(text_parts)}
        return

    if isinstance(raw, UserMessage):
        # Tool results ride in on the next user turn.
        for block in getattr(raw, "content", None) or [] if isinstance(getattr(raw, "content", None), list) else []:
            if isinstance(block, ToolResultBlock):
                content = _unwrap_tool_result(block.content)
                yield {
                    "type": "tool_result",
                    "id": block.tool_use_id,
                    "output": content,
                    "is_error": bool(block.is_error),
                }
            elif isinstance(block, ServerToolResultBlock):
                yield {"type": "tool_result", "id": block.tool_use_id, "output": _json_text(block.content), "is_error": False}
        return

    if isinstance(raw, sdk.ResultMessage):
        if getattr(raw, "is_error", False):
            reason = getattr(raw, "stop_reason", None) or getattr(raw, "result", None) or "loop error"
            errors = getattr(raw, "errors", None)
            if errors:
                reason = "; ".join(str(e) for e in errors)
            yield {"type": "error", "message": str(reason)}
        # Usage was previously discarded, which made platform billing
        # impossible. Emit it as a terminal `usage` event; the caller decides
        # whether to meter it (platform credential) or ignore it (BYOK).
        usage_event = _usage_event(raw)
        if usage_event is not None:
            yield usage_event
        return

    # SystemMessage / hook / task notifications: no user-facing content.
    return


__all__ = [
    "ClaudeSdkConfig",
    "ClaudeSdkRuntime",
    "build_mcp_server",
    "build_options",
    "normalize_message",
    "MCP_SERVER_NAME",
]
