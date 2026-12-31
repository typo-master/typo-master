#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""常驻 autopilot。

一轮接一轮地搜索、审核、修 typo / issue。默认提 PR。
两轮之间休眠，状态写在 data/autopilot_state.json，停掉再启动不会丢配置。
"""

from __future__ import annotations

import argparse
import json
import os
import signal
import sys
import threading
import time
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

# 直接 python path/to/autopilot_loop.py 时，src 不在 sys.path 上。
# 必须先插入路径再做包导入，否则相对导入直接失败。
_ROOT = Path(__file__).resolve().parents[3]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from src.web3_typo_hunter.core.contribution_orchestrator import ContributionOrchestrator
from src.web3_typo_hunter.core.github_client import GitHubClient, resolve_github_token
from src.web3_typo_hunter.utils.logger import logger

STATE_PATH = Path("data/autopilot_state.json")
_STOP = False


def _handle_stop(signum, _frame):
    global _STOP
    logger.info(f"收到信号 {signum}，本轮结束后退出")
    _STOP = True


def _install_stop_signals() -> Optional[Tuple[Any, Any]]:
    """只在主线程注册 SIGINT/SIGTERM。其它线程注册会抛 ValueError，循环还没开始就退出。"""
    if threading.current_thread() is not threading.main_thread():
        logger.info("非主线程，跳过信号注册，循环继续执行")
        return None
    try:
        previous = (
            signal.signal(signal.SIGINT, _handle_stop),
            signal.signal(signal.SIGTERM, _handle_stop),
        )
    except ValueError:
        logger.info("当前线程不能注册信号，循环继续执行")
        return None
    return previous


def _restore_stop_signals(previous: Optional[Tuple[Any, Any]]) -> None:
    if previous is None:
        return
    signal.signal(signal.SIGINT, previous[0])
    signal.signal(signal.SIGTERM, previous[1])


def run_forever(args: argparse.Namespace) -> None:
    """按间隔反复跑 autopilot，直到收到 SIGINT/SIGTERM。"""
    previous_signals = _install_stop_signals()
    try:
        _run_forever(args)
    finally:
        _restore_stop_signals(previous_signals)


def _run_forever(args: argparse.Namespace) -> None:
    token = resolve_github_token(getattr(args, "token", None))
    if not token:
        raise SystemExit("缺少 GitHub token：传 --token、设置 GITHUB_TOKEN，或先 gh auth login")

    kinds = [part.strip() for part in args.kinds.split(",") if part.strip()]
    orch = ContributionOrchestrator(github_client=GitHubClient(token=token))
    llm = _load_llm()
    runs = 0

    while not _STOP and (args.max_runs <= 0 or runs < args.max_runs):
        runs += 1
        logger.info("autopilot 第 %s 轮 create_pr=%s kinds=%s", runs, args.create_pr, kinds)
        try:
            result = orch.run_autopilot(
                days=args.days,
                min_stars=args.min_stars,
                search_limit=args.search_limit,
                max_prs=args.max_prs,
                create_pr=args.create_pr,
                min_score=args.min_score,
                query=args.query or None,
                languages=[part.strip() for part in args.languages.split(",") if part.strip()] or None,
                kinds=kinds,
                llm_client=llm,
            )
        except Exception as exc:
            logger.exception("autopilot 本轮失败: %s", exc)
            result = {"success": False, "error": str(exc)}
        _write_state({"run": runs, "finished_at": time.time(), "result": _shrink(result)})
        logger.info("autopilot 第 %s 轮完成：%s", runs, _gate_line(result))
        if _STOP or (args.max_runs > 0 and runs >= args.max_runs):
            break
        if args.interval <= 0:
            continue
        logger.info("休眠 %s 秒", args.interval)
        _sleep(args.interval)


def _sleep(seconds: int) -> None:
    deadline = time.time() + seconds
    while time.time() < deadline and not _STOP:
        time.sleep(min(5, deadline - time.time()))


def _write_state(payload: Dict[str, Any]) -> None:
    STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    STATE_PATH.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def _gate_line(result: Dict[str, Any]) -> str:
    """一轮的过程指标：候选 / 过闸 / 被挡（带 code）/ PR。

    只打 prs_created 时，日志无法回答"这轮到底有没有找到东西、是不是全被闸门挡了"。
    """
    gates = result.get("gates") or {}
    codes = gates.get("codes") or {}
    broken_down = "、".join(f"{code}={count}" for code, count in sorted(codes.items()))
    return (
        f"候选 {result.get('candidates', 0)}"
        f" / 过闸 {gates.get('passed', 0)}"
        f" / 被挡 {gates.get('blocked', 0)}"
        + (f"（{broken_down}）" if broken_down else "")
        + f" / PR {result.get('prs_created', 0)}"
    )


def _memory_summary() -> Dict[str, Any]:
    """记忆库摘要：被拉黑/被拒的仓库数，方便运维排查“又骚扰了谁”。"""
    try:
        import src.web3_typo_hunter.core.pr_memory as memory

        return {
            "blocked_or_rejected": len(memory.rejected_repos()),
            "template_heavy_repos": len(memory.template_heavy_repos()),
        }
    except Exception:  # noqa: BLE001 - 状态摘要失败不能影响主流程
        return {}


def _shrink(result: Dict[str, Any]) -> Dict[str, Any]:
    """状态文件只留摘要，避免把仓库内容写进去。"""
    attempts = result.get("attempts") or []
    return {
        "pr_memory": _memory_summary(),
        "success": result.get("success"),
        "dry_run": result.get("dry_run"),
        "kinds": result.get("kinds"),
        "candidates": result.get("candidates"),
        "attempted": result.get("attempted"),
        "prs_created": result.get("prs_created"),
        # 过程指标：过闸/被挡/被挡原因。状态文件是运维唯一能看到的东西，
        # 缺了它就只能盯着 prs_created 猜「是没找到还是全被挡了」。
        "gates": result.get("gates"),
        "error": result.get("error"),
        "attempts": [
            {
                "repo": item.get("repo"),
                "kind": item.get("kind"),
                "pr_created": item.get("pr_created"),
                "pr_url": item.get("pr_url"),
                "reason": item.get("reason") or item.get("error"),
            }
            for item in attempts[:20]
        ],
    }


def _gh_token() -> str:
    """本机 gh 登录态。不读环境变量，也不把 token 写进日志。"""
    from src.web3_typo_hunter.core.github_client import _read_gh_auth_token

    return _read_gh_auth_token()


def _read_llm_config() -> Dict[str, Any]:
    """读取 config.yml 的 llm 段。环境变量仍由 _load_llm 优先覆盖。"""
    try:
        import yaml

        path = _ROOT / "config.yml"
        if not path.is_file():
            return {}
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        section = data.get("llm") if isinstance(data, dict) else None
        return section if isinstance(section, dict) else {}
    except Exception as exc:  # noqa: BLE001 - 配置错误不应阻断 autopilot
        logger.info("读取 config.yml 的 LLM 配置失败: %s", exc)
        return {}


def _expand_config_value(value: Any) -> str:
    if not isinstance(value, str):
        return ""
    value = value.strip()
    if value.startswith("${") and value.endswith("}"):
        value = os.environ.get(value[2:-1], "")
    else:
        value = os.path.expandvars(value)
    value = value.strip()
    return "" if "${" in value else value


def _load_llm():
    """按环境变量 > config.yml > 默认值构造 LLM 客户端。

    之前的实现引用了不存在的 LLMClient 类，而且只在 issue/translation 模式
    下加载，导致 typo PR 一直走固定模板。这里统一加载，供 PR 文案生成使用。
    不可用时返回 None，调用方会退回对应语言的模板。
    """
    try:
        from src.agent_framework.llm_client import LLMClientConfig, OpenAICompatibleResponsesClient
    except Exception as exc:  # noqa: BLE001
        logger.info("LLM 客户端不可用，PR 文案使用模板: %s", exc)
        return None

    config = _read_llm_config()
    api_key = (os.environ.get("OPENAI_API_KEY") or _expand_config_value(config.get("api_key"))).strip()
    base_url = (
        os.environ.get("OPENAI_BASE_URL")
        or _expand_config_value(config.get("base_url"))
        or "https://api.openai.com"
    ).strip()
    model = (
        os.environ.get("OPENAI_MODEL")
        or _expand_config_value(config.get("model"))
        or "gpt-5.4"
    ).strip()

    if not api_key:
        logger.info("LLM 未配置（缺少 OPENAI_API_KEY），PR 文案使用模板")
        return None

    enabled_override = os.environ.get("LLM_ENABLED")
    if enabled_override is not None and enabled_override.strip().lower() in {"0", "false", "no", "off"}:
        logger.info("LLM_ENABLED 已关闭，PR 文案使用模板")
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
        logger.info("LLM 配置不完整，PR 文案使用模板")
        return None
    logger.info("LLM 已启用: model=%s base_url=%s", model, base_url)
    return client


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="常驻蹭 PR：搜索、审核、修复、可选提 PR")
    parser.add_argument("--token", default=None)
    parser.add_argument("--days", type=int, default=30)
    parser.add_argument("--min-stars", type=int, default=50)
    parser.add_argument("--search-limit", type=int, default=10)
    parser.add_argument("--max-prs", type=int, default=1)
    parser.add_argument("--min-score", type=float, default=0.0)
    parser.add_argument("--query", default="", help="自定义 GitHub 搜索，留空则按语言扫活跃仓库")
    parser.add_argument("--languages", default="Python,TypeScript,Go,Rust,JavaScript")
    parser.add_argument("--kinds", default="typo,issue", help="逗号分隔：typo,issue,translation")
    parser.add_argument("--interval", type=int, default=3600, help="两轮间隔秒数")
    parser.add_argument("--max-runs", type=int, default=0, help="0 表示一直跑")
    parser.add_argument("--create-pr", action=argparse.BooleanOptionalAction, default=True,
                        help="默认提 PR。--no-create-pr 只审核")
    return parser


def main() -> None:
    run_forever(build_parser().parse_args())


if __name__ == "__main__":
    main()
