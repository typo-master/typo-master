"""The CLI appends ``/v1/messages`` to ANTHROPIC_BASE_URL.

Users configure an *OpenAI-style* base (``https://host/v1``, the platform
default included). Forwarding that verbatim makes the CLI call
``https://host/v1/v1/messages`` and the gateway answers 404
("There's an issue with the selected model"). These tests pin the rule that
keeps both shapes working.
"""
import pytest

from src.agent_framework.claude_sdk_runtime import ClaudeSdkConfig, build_options


@pytest.mark.unit
@pytest.mark.parametrize(
    "configured, expected",
    [
        ("https://claude-api.myaigchub.cn/v1", "https://claude-api.myaigchub.cn"),
        ("https://claude-api.myaigchub.cn/v1/", "https://claude-api.myaigchub.cn"),
        ("https://api.anthropic.com", "https://api.anthropic.com"),
        ("https://proxy.example/v2/v1", "https://proxy.example/v2"),
    ],
)
def test_openai_style_base_is_trimmed_for_the_cli(configured, expected):
    options = build_options(
        ClaudeSdkConfig(model="m", api_base_url=configured, api_key="k"), "sys"
    )
    assert options.env["ANTHROPIC_BASE_URL"] == expected


@pytest.mark.unit
def test_model_env_also_covers_the_cli_side_queries(monkeypatch):
    """Session titles / helper queries use the CLI's built-in model ids unless
    every tier is pointed at our model, so a gateway that only serves one
    model answers "unrecognized_model" for them."""
    for name in ("ANTHROPIC_MODEL", "ANTHROPIC_DEFAULT_HAIKU_MODEL",
                 "ANTHROPIC_SMALL_FAST_MODEL"):
        monkeypatch.delenv(name, raising=False)
    options = build_options(
        ClaudeSdkConfig(model="deepseek-v4.1-flash", api_base_url="https://p/v1",
                        api_key="k"),
        "sys",
    )
    assert options.env["ANTHROPIC_MODEL"] == "deepseek-v4.1-flash"
    assert options.env["ANTHROPIC_DEFAULT_HAIKU_MODEL"] == "deepseek-v4.1-flash"
    assert options.env["ANTHROPIC_SMALL_FAST_MODEL"] == "deepseek-v4.1-flash"
    assert options.env["CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC"] == "1"


@pytest.mark.unit
def test_builtin_cli_tools_are_disabled_and_ambient_config_ignored():
    """The loop may use exactly the product's MCP tools.

    Live check 2026-12-27: the CLI inherited the server's environment and the
    project's ``.claude/`` settings, so the model had Bash/Read/Grep and ran a
    real ``ls``/``grep`` against the working tree. ``tools=[]``,
    ``setting_sources=[]`` and ``strict_mcp_config`` are what actually turn
    that off — an empty ``allowed_tools`` list alone did not.
    """
    options = build_options(
        ClaudeSdkConfig(model="m", api_base_url="https://gw/v1", api_key="k"),
        "prompt",
        mcp_server=object(),
    )
    assert options.tools == []
    assert options.setting_sources == []
    assert options.strict_mcp_config is True
    # The product's own tools stay reachable.
    assert options.allowed_tools == ["mcp__typo-master__*"]
