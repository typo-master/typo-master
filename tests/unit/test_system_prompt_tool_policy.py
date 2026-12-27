"""
The system prompt must match the tools that are actually reachable.

A live run on 2026-12-27 showed the model inventing ``mcp__claude-code__Bash``
after the built-in tools had been switched off (``tools=[]`` in
``build_options``). It spent the whole turn budget on calls that cannot
resolve, and the turn looked failed even when the question was answered.
The prompt now states the policy explicitly; these tests keep it from
drifting away from ``build_options`` again.
"""

import pytest

from src.agent_framework.claude_sdk_runtime import MCP_SERVER_NAME, ClaudeSdkConfig, build_options
from src.agents.typo_master_agent import TypoMasterAgent

pytestmark = pytest.mark.unit


def _prompt() -> str:
    # ``_system_prompt`` is pure text generation; skip the heavy initialize().
    return TypoMasterAgent.__new__(TypoMasterAgent)._system_prompt()


def test_prompt_names_the_project_mcp_tools_as_the_only_option():
    prompt = _prompt()
    assert f"mcp__{MCP_SERVER_NAME}__*" in prompt
    assert "There is no Bash, Read, Write, Grep, Glob, or WebFetch" in prompt


def test_prompt_warns_off_the_hallucinated_claude_code_server():
    assert "Do not try ``mcp__claude-code__*``" in _prompt()


def test_prompt_and_options_agree_that_builtin_tools_are_off():
    # The project MCP server is present (as in a real loop), so the allowed
    # list must be exactly those tools and nothing else.
    options = build_options(ClaudeSdkConfig(), _prompt(), {"type": "sdk", "name": MCP_SERVER_NAME})
    assert options.tools == []
    assert options.allowed_tools == [f"mcp__{MCP_SERVER_NAME}__*"]
