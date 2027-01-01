#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""按环境变量 > config.yml > 默认值构造默认 LLM 客户端。

原先这段逻辑只长在 ``autopilot_loop`` 里，于是只有 autopilot 那一条链路能拿到
LLM；旧的产品链路 ``processor/pr_creator.py`` 拿不到，PR 正文永远是配置里的
固定模板（"祝项目越来越好"）。这里把构造逻辑收成一处，任何需要"现场写文案"
的入口都从这里取客户端；取不到就返回 None，调用方必须给出与改动绑定的兜底，
而不是回退到通用模板。
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Dict

from ..web3_typo_hunter.utils.logger import logger

#: 仓库根目录。本文件位于 src/agent_framework/。
_ROOT = Path(__file__).resolve().parents[2]


def read_llm_config() -> Dict[str, Any]:
    """读取 config.yml 的 llm 段。环境变量仍由 ``load_default_llm`` 优先覆盖。"""
    try:
        import yaml

        path = _ROOT / "config.yml"
        if not path.is_file():
            return {}
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        section = data.get("llm") if isinstance(data, dict) else None
        return section if isinstance(section, dict) else {}
    except Exception as exc:  # noqa: BLE001 - 配置错误不应阻断文案生成
        logger.info("读取 config.yml 的 LLM 配置失败: %s", exc)
        return {}


def expand_config_value(value: Any) -> str:
    """把 ``${ENV_VAR}`` 占位符换成环境变量值；解析不完整时返回空。"""
    if not isinstance(value, str):
        return ""
    value = value.strip()
    if value.startswith("${") and value.endswith("}"):
        value = os.environ.get(value[2:-1], "")
    else:
        value = os.path.expandvars(value)
    value = value.strip()
    return "" if "${" in value else value


def load_default_llm():
    """按环境变量 > config.yml > 默认值构造 LLM 客户端；不可用时返回 None。

    返回值只是"能调模型的东西"，不承诺文案质量——调用方必须自己判断
    ``is_enabled``，并在拿不到时用现场证据（文件、原句、改后句）拼兜底文案。
    """
    try:
        from .llm_client import LLMClientConfig, OpenAICompatibleResponsesClient
    except Exception as exc:  # noqa: BLE001
        logger.info("LLM 客户端不可用，文案改用现场兜底: %s", exc)
        return None

    config = read_llm_config()
    api_key = (
        os.environ.get("OPENAI_API_KEY") or expand_config_value(config.get("api_key"))
    ).strip()
    base_url = (
        os.environ.get("OPENAI_BASE_URL")
        or expand_config_value(config.get("base_url"))
        or "https://api.openai.com"
    ).strip()
    model = (
        os.environ.get("OPENAI_MODEL")
        or expand_config_value(config.get("model"))
        or "gpt-5.4"
    ).strip()

    if not api_key:
        logger.info("LLM 未配置（缺少 OPENAI_API_KEY），文案改用现场兜底")
        return None

    enabled_override = os.environ.get("LLM_ENABLED")
    if enabled_override is not None and enabled_override.strip().lower() in {"0", "false", "no", "off"}:
        logger.info("LLM_ENABLED 已关闭，文案改用现场兜底")
        return None

    try:
        timeout = float(os.environ.get("OPENAI_TIMEOUT") or config.get("timeout") or 30)
        max_tokens = int(
            os.environ.get("OPENAI_MAX_OUTPUT_TOKENS") or config.get("max_output_tokens") or 800
        )
    except (TypeError, ValueError):
        timeout, max_tokens = 30.0, 800

    client = OpenAICompatibleResponsesClient(
        LLMClientConfig(
            enabled=True,
            base_url=base_url,
            api_key=api_key,
            model=model,
            timeout=max(1.0, min(timeout, 300.0)),
            max_output_tokens=max(200, min(max_tokens, 10000)),
        )
    )
    if not client.is_enabled:
        logger.info("LLM 配置不完整，文案改用现场兜底")
        return None
    logger.info("LLM 已启用: model=%s base_url=%s", model, base_url)
    return client
