#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
命令行入口脚本 - 提供命令行界面操作Web3TypoHunter Agent系统
"""

import argparse
import asyncio
import json
import sys
from pathlib import Path

# 直接运行本文件时，sys.path[0] 是 src/scripts，仓库根不在导入路径上。
_ROOT = Path(__file__).resolve().parents[2]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from src.agents.coordinator_agent import CoordinatorAgent
from src.agents.decision_agent import DecisionAgent
from src.agent_framework.logger import get_logger

logger = get_logger(__name__)


def parse_args():
    """解析命令行参数"""
    parser = argparse.ArgumentParser(
        description="Web3 Typo Hunter Agent - 基于Agent的Web3拼写错误查找工具",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
示例:
  # 查找潜在空投项目
  python web3_typo_hunter_cli.py find --token YOUR_TOKEN --days 30 --min-stars 100 --limit 50

  # 扫描单个项目
  python web3_typo_hunter_cli.py scan --token YOUR_TOKEN --repo owner/repo --create-pr

  # 批量处理项目
  python web3_typo_hunter_cli.py process --token YOUR_TOKEN --days 30 --min-stars 100 --limit 5 --create-pr

  # 检查LLM API连通性（需设置 OPENAI_API_KEY/OPENAI_BASE_URL/OPENAI_MODEL）
  python web3_typo_hunter_cli.py llm-check

  # 查看当前 Agent 能力矩阵
  python web3_typo_hunter_cli.py capabilities
        """
    )

    # 顶级子命令
    subparsers = parser.add_subparsers(dest="command", help="子命令")

    # 'find' 子命令，用于查找潜在项目
    find_parser = subparsers.add_parser("find", help="查找潜在空投的Web3项目")
    find_parser.add_argument("--token", type=str, required=True, help="GitHub API令牌")
    find_parser.add_argument("--days", type=int, default=30, help="最近活动天数 (默认30)")
    find_parser.add_argument("--min-stars", type=int, default=100, help="最小星星数 (默认100)")
    find_parser.add_argument("--limit", type=int, default=50, help="返回结果数量限制 (默认50)")
    find_parser.add_argument("--format", type=str, choices=["csv", "excel", "json"], default="csv", help="输出格式 (默认csv)")

    # 'scan' 子命令，用于扫描单个项目
    scan_parser = subparsers.add_parser("scan", help="扫描单个项目的拼写错误")
    scan_parser.add_argument("--token", type=str, required=True, help="GitHub API令牌")
    scan_parser.add_argument("--repo", type=str, required=True, help="仓库完整名称 (owner/repo)")
    scan_parser.add_argument("--create-pr", action="store_true", help="创建PR")

    # 'process' 子命令，用于批量处理项目
    process_parser = subparsers.add_parser("process", help="批量处理Web3项目")
    process_parser.add_argument("--token", type=str, required=True, help="GitHub API令牌")
    process_parser.add_argument("--days", type=int, default=30, help="最近活动天数 (默认30)")
    process_parser.add_argument("--min-stars", type=int, default=100, help="最小星星数 (默认100)")
    process_parser.add_argument("--limit", type=int, default=5, help="处理项目数量限制 (默认5)")
    process_parser.add_argument("--create-pr", action="store_true", help="创建PR")

    # 'llm-check' 子命令，检查 OpenAI 兼容 API
    subparsers.add_parser("llm-check", help="检查 LLM API 连通性和 DecisionAgent 接入")

    # 'capabilities' 子命令，查看能力矩阵
    cap_parser = subparsers.add_parser("capabilities", help="查看 Type Agent 当前能力")
    cap_parser.add_argument("--token", type=str, required=False, help="可选 GitHub Token，用于后续联网能力验证")

    # 'translate' 子命令 - 翻译文档
    translate_parser = subparsers.add_parser("translate", help="翻译仓库 README 文档")
    translate_parser.add_argument("--token", type=str, required=True, help="GitHub API令牌")
    translate_parser.add_argument("--repo", type=str, required=True, help="仓库完整名称 (owner/repo)")
    translate_parser.add_argument("--target-lang", type=str, default="zh", help="目标语言代码 (默认: zh)")

    # 'find-issues' 子命令 - 查找 Issues
    find_issues_parser = subparsers.add_parser("find-issues", help="查找仓库中的可贡献 Issues")
    find_issues_parser.add_argument("--token", type=str, required=True, help="GitHub API令牌")
    find_issues_parser.add_argument("--repo", type=str, required=True, help="仓库完整名称 (owner/repo)")
    find_issues_parser.add_argument("--limit", type=int, default=30, help="最大 Issue 数量 (默认: 30)")

    # 'autopilot' 子命令 - 搜索、扫描、可选提 PR，一条命令跑完
    autopilot_parser = subparsers.add_parser(
        "autopilot",
        help="一条指令：搜索仓库、找达标错词并创建 pull request",
        description="不加额外创建开关就会创建 pull request。--no-create-pr 显式关闭创建。",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    autopilot_parser.add_argument(
        "--token",
        type=str,
        required=False,
        help="GitHub API令牌。缺省依次读 GITHUB_TOKEN 和 gh auth token",
    )
    autopilot_parser.add_argument("--days", type=int, default=30, help="最近活动天数 (默认30)")
    autopilot_parser.add_argument("--min-stars", type=int, default=50, help="最小星星数 (默认50)")
    autopilot_parser.add_argument("--search-limit", type=int, default=10, help="候选仓库数量 (默认10)")
    autopilot_parser.add_argument("--max-prs", type=int, default=1, help="单次最多创建的 PR 数 (默认1)")
    autopilot_parser.add_argument("--min-score", type=float, default=0.0, help="最低易蹭度分数 (默认0)")
    autopilot_parser.add_argument("--query", type=str, default="", help="自定义 GitHub 搜索，留空则不限 Web3 topic")
    autopilot_parser.add_argument(
        "--languages",
        type=str,
        default="Python,TypeScript,Go,Rust,JavaScript",
        help="无 query/topic 时按这些语言搜索",
    )
    autopilot_parser.add_argument(
        "--kinds",
        type=str,
        default="typo,issue,bug,security",
        help="逗号分隔：typo,issue,translation,bug,security",
    )
    autopilot_parser.add_argument("--interval", type=int, default=0, help="大于 0 时按秒循环，直到中断")
    autopilot_parser.add_argument("--max-runs", type=int, default=1, help="循环次数，0 表示一直跑")
    autopilot_parser.add_argument(
        "--create-pr",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="默认就会创建 pull request。--no-create-pr 显式关闭创建，不做远程写入",
    )

    # 'block-repo' / 'unblock-repo' / 'blocked-repos' — 用户级屏蔽名单
    block_parser = subparsers.add_parser("block-repo", help="屏蔽一个仓库或组织，之后不再分析/提 PR")
    block_parser.add_argument("--target", required=True, help="owner/repo，或 owner 表示整个组织")
    block_parser.add_argument("--reason", default="", help="屏蔽原因")
    block_parser.add_argument("--days", type=int, default=None, help="临时屏蔽天数；缺省为永久")

    unblock_parser = subparsers.add_parser("unblock-repo", help="解除对仓库/组织的屏蔽")
    unblock_parser.add_argument("--target", required=True, help="owner/repo 或 owner")

    subparsers.add_parser("blocked-repos", help="列出当前生效的屏蔽项")

    optin_parser = subparsers.add_parser(
        "optin-repo",
        help="显式允许向一个**别人的**仓库提 PR（默认对陌生仓一律拒绝）",
    )
    optin_parser.add_argument("--target", required=True, help="owner/repo")
    optin_parser.add_argument("--reason", default="", help="为什么这个仓库值得提交")
    optin_parser.add_argument("--days", type=int, default=None, help="有效期天数；缺省为长期")

    optout_parser = subparsers.add_parser("optout-repo", help="撤销某个仓库的 opt-in")
    optout_parser.add_argument("--target", required=True, help="owner/repo")

    subparsers.add_parser("optin-repos", help="列出当前允许提交的外部仓库")

    subparsers.add_parser(
        "contribution-scope",
        help="查看某个仓库是否允许提交（依据 GitHub 真实 push 权限，陌生仓默认拒绝）",
    ).add_argument("--target", required=True, help="owner/repo")

    contributable_parser = subparsers.add_parser(
        "contributable-repos",
        help="列出命中 push 权限的可写仓 + 星标 + 历史战绩（只读，不提 PR）",
    )
    contributable_parser.add_argument("--limit", type=int, default=40, help="最多列出多少个仓")
    contributable_parser.add_argument("--min-stars", type=int, default=0, help="只列至少这么多星的仓")
    contributable_parser.add_argument("--json", action="store_true", help="输出原始 JSON")

    metrics_parser = subparsers.add_parser(
        "metrics",
        help="打印 PR 价值指标（合并率/负反馈率/体量/重复提交），默认最近 90 天",
    )
    metrics_parser.add_argument(
        "--days", type=int, default=90,
        help="统计窗口天数；传 0 表示全量",
    )
    metrics_parser.add_argument("--json", action="store_true", help="输出原始 JSON")

    backfill_parser = subparsers.add_parser(
        "backfill-prs",
        help="把旧账本/日志里的 PR 补进记忆库，使合并结果与价值指标能覆盖历史提交",
    )
    backfill_parser.add_argument("--limit", type=int, default=50, help="本次最多补多少条")

    gate_log_parser = subparsers.add_parser(
        "gate-log",
        help="看过闸候选率：每次提交尝试的过闸/被挡分布与判定码",
    )
    gate_log_parser.add_argument("--path", default="", help="账本路径（缺省 data/gate_log.jsonl）")
    gate_log_parser.add_argument("--json", action="store_true", help="输出原始 JSON")

    candidates_parser = subparsers.add_parser(
        "candidates",
        help="看候选排序：同一批候选接入仓级战绩前后的排名变化（只读，不提 PR）",
    )
    candidates_parser.add_argument(
        "--candidate", action="append", default=[], metavar="REPO[:STARS[:TYPOS]]",
        help="候选，形如 acme/widget:900:3（可重复）；缺省用内置的真实仓样本",
    )
    candidates_parser.add_argument("--json", action="store_true", help="输出原始 JSON")

    quality_parser = subparsers.add_parser("check-pr", help="干跑 PR 质量闸门，判断这次改动会不会被拒")
    quality_parser.add_argument("--kind", default="typo", help="typo/bug/security/issue/translation")
    quality_parser.add_argument("--repo", required=False, default="", help="owner/repo")
    quality_parser.add_argument("--path", default="", help="目标文件路径")
    quality_parser.add_argument("--typos", type=int, default=0, help="修复的 typo 处数")
    quality_parser.add_argument("--files", type=int, default=1, help="改动文件数")
    quality_parser.add_argument("--stars", type=int, default=None, help="仓库星标")
    quality_parser.add_argument("--title", default="", help="拟用 PR 标题")
    quality_parser.add_argument("--body", default="", help="拟用 PR 正文")


    deadlinks_parser = subparsers.add_parser(
        "dead-links", help="扫描仓库 Markdown 里的死链（相对路径断链 + 锚点断链）"
    )
    deadlinks_parser.add_argument("--repo", required=True, help="仓库完整名称 (owner/repo)")
    deadlinks_parser.add_argument("--token", default="", help="GitHub API令牌（缺省读 GITHUB_TOKEN 或 gh auth token）")
    deadlinks_parser.add_argument("--branch", default="", help="分支（缺省用仓库默认分支）")
    deadlinks_parser.add_argument("--limit", type=int, default=40, help="最多扫描多少个 Markdown 文件")
    deadlinks_parser.add_argument("--json", action="store_true", help="输出原始 JSON")

    # 'find-contributions' 子命令 - 批量查找贡献机会
    find_contributions_parser = subparsers.add_parser("find-contributions", help="批量查找多个仓库的贡献机会")
    find_contributions_parser.add_argument("--token", type=str, required=True, help="GitHub API令牌")
    find_contributions_parser.add_argument(
        "--repos",
        nargs="+",
        required=True,
        help="仓库列表 (空格分隔，如: owner/repo1 owner/repo2)"
    )
    find_contributions_parser.add_argument("--limit", type=int, default=10, help="每个仓库最大 Issue 数量 (默认: 10)")

    args = parser.parse_args()

    # 如果没有指定命令，显示帮助
    if not args.command:
        parser.print_help()
        sys.exit(1)

    return args


async def run_find_command(args):
    """执行find命令"""
    logger.info("=== 查找潜在空投项目 ===")
    logger.info(f"参数: days={args.days}, min_stars={args.min_stars}, limit={args.limit}")

    coordinator = CoordinatorAgent(github_token=args.token)
    await coordinator.initialize()
    await coordinator.start()

    try:
        result = await coordinator.process_task({
            "type": "run_workflow",
            "workflow": "batch_projects",
            "days": args.days,
            "min_stars": args.min_stars,
            "limit": args.limit,
            "create_pr": False,
        })
        logger.info("发现任务完成")
        logger.info("结果: %s", json.dumps(result, ensure_ascii=False))
        return result
    finally:
        await coordinator.stop()


async def run_scan_command(args):
    """执行scan命令"""
    logger.info("=== 扫描项目 ===")
    logger.info(f"仓库: {args.repo}, 创建PR: {args.create_pr}")

    coordinator = CoordinatorAgent(github_token=args.token)
    await coordinator.initialize()
    await coordinator.start()

    try:
        owner, repo = args.repo.split("/")
        result = await coordinator.process_task({
            "type": "run_workflow",
            "workflow": "single_project",
            "owner": owner,
            "repo": repo,
            "create_pr": args.create_pr,
        })

        logger.info("扫描任务完成")
        logger.info("结果: %s", json.dumps(result, ensure_ascii=False))
        return result
    finally:
        await coordinator.stop()


async def run_process_command(args):
    """执行process命令"""
    logger.info("=== 批量处理项目 ===")
    logger.info(f"参数: days={args.days}, min_stars={args.min_stars}, limit={args.limit}, create_pr={args.create_pr}")

    coordinator = CoordinatorAgent(github_token=args.token)
    await coordinator.initialize()
    await coordinator.start()

    try:
        result = await coordinator.process_task({
            "type": "run_workflow",
            "workflow": "batch_projects",
            "days": args.days,
            "min_stars": args.min_stars,
            "limit": args.limit,
            "create_pr": args.create_pr,
        })

        logger.info("批量处理任务完成")
        logger.info("结果: %s", json.dumps(result, ensure_ascii=False))
        return result
    finally:
        await coordinator.stop()


async def run_llm_check_command():
    """执行 llm-check 命令"""
    logger.info("=== LLM API 连通性检查 ===")

    agent = DecisionAgent()
    await agent.initialize()

    try:
        health_result = await agent.process_task({"type": "llm_health_check"})
        logger.info("LLM健康检查: %s", json.dumps(health_result, ensure_ascii=False))

        if not health_result.get("success"):
            return health_result

        sample_decision = await agent.process_task({
            "type": "recommend_action",
            "context": {
                "project": {"stars": 120, "activity_score": 80},
                "scan_result": {"total_typos": 4},
            },
        })
        logger.info("DecisionAgent 样例决策: %s", json.dumps(sample_decision, ensure_ascii=False))

        return {
            "success": True,
            "health": health_result,
            "sample_decision": sample_decision,
        }
    finally:
        await agent.stop()


async def run_check_pr_command(args):
    """干跑质量闸门：这次改动会不会被判为垃圾 PR。"""
    from src.web3_typo_hunter.core.pr_quality import check_candidate

    verdict = check_candidate(
        kind=args.kind, repo=args.repo, path=args.path,
        typos_fixed=args.typos, files_changed=args.files,
        stars=args.stars, title=args.title, body=args.body,
        # 干跑即“如果现在提交”：能否碰这个仓库 / 拉黑 / 冷却 / 堆积一并算进去，
        # 和真实提交同口径。
        repo_gate=True,
    )
    payload = verdict.as_dict()
    logger.info("PR 质量预检: %s", json.dumps(payload, ensure_ascii=False))
    return payload


async def run_dead_links_command(args):
    """干跑死链检查：给出可复核的命中文档/行号/目标清单。"""
    from src.web3_typo_hunter.core import dead_links
    from src.web3_typo_hunter.core.github_client import GitHubClient, resolve_github_token

    if "/" not in args.repo:
        raise SystemExit("--repo 需要 owner/repo 形式")
    owner, repo = args.repo.split("/", 1)
    client = GitHubClient(resolve_github_token(args.token or None))
    result = dead_links.scan_github_repo(
        owner, repo, client=client, branch=(args.branch or None), limit=args.limit
    )
    if getattr(args, "json", False):
        logger.info(json.dumps(result, ensure_ascii=False))
    else:
        logger.info(
            "死链检查 %s@%s：判定 %d 个 Markdown，%d 条死链，%d 个文件读不到",
            result.get("repo"), result.get("branch"), result.get("checked", 0),
            len(result.get("dead") or []), len(result.get("unreadable") or []),
        )
        if result.get("error"):
            logger.info("本轮未完成判定：%s", result["error"])
        for item in result.get("dead") or []:
            logger.info(
                "  %s:%s -> %s (%s)",
                item["source"], item["line"], item["target"], item["reason"],
            )
    return result


async def run_metrics_command(args):
    """打印 PR 价值指标：合并率、维护者负反馈率、平均体量、重复提交。"""
    from src.web3_typo_hunter.core import value_metrics

    summary = value_metrics.summarize(days=args.days or None)
    if getattr(args, "json", False):
        logger.info(value_metrics.dumps(summary))
    else:
        logger.info(value_metrics.format_report(summary))
    return summary


async def run_backfill_prs_command(args):
    """把旧账本/日志里的 PR 补进记忆库（幂等，可反复运行）。"""
    from src.web3_typo_hunter.core.pr_memory import backfill_from_history

    result = backfill_from_history(limit=args.limit)
    logger.info("PR 记忆回填: %s", json.dumps(result, ensure_ascii=False))
    return result


#: 不带 --candidate 时的样本：本机真实账本里已被拒过/有战绩的仓 + 三个真实陌生仓。
#: 960 星 / 3 处是这几个仓量级上可比的一档，专门用来展示「战绩只在同档内决定先后」。
SAMPLE_CANDIDATES = (
    {"repo": "easytarget/esp32-cam-webserver", "stars": 960, "estimated_typos": 3},
    {"repo": "magic-wormhole/magic-wormhole", "stars": 1600, "estimated_typos": 3},
    {"repo": "SecurityFTW/cs-suite", "stars": 960, "estimated_typos": 3},
    {"repo": "thomwolf/Magic-Sand", "stars": 960, "estimated_typos": 3},
    {"repo": "kmhmubin/Face-Recognition-Attendance-System", "stars": 960, "estimated_typos": 3},
)


async def run_candidates_command(args):
    """候选排序视图：只读，把「接战绩前 vs 接战绩后」的排名并排摆出来。"""
    from src.web3_typo_hunter.core.candidate_view import build_candidate_view, format_candidate_view

    specs = getattr(args, "candidate", None) or []
    candidates = []
    for spec in specs:
        parts = str(spec).split(":")
        repo = parts[0].strip()
        if "/" not in repo:
            raise SystemExit(f"--candidate 需要 owner/repo 形式: {spec!r}")
        stars = int(parts[1]) if len(parts) > 1 and parts[1] else 900
        typos = int(parts[2]) if len(parts) > 2 and parts[2] else 3
        candidates.append({"repo": repo, "stars": stars, "estimated_typos": typos})
    if not candidates:
        candidates = list(SAMPLE_CANDIDATES)
    view = build_candidate_view(candidates)
    if getattr(args, "json", False):
        logger.info(json.dumps(view, ensure_ascii=False))
    else:
        for line in format_candidate_view(view).splitlines():
            logger.info(line)
    return view


async def run_gate_log_command(args):
    """过闸候选率：分母是所有提交尝试，被挡的同样计入。"""
    from src.web3_typo_hunter.core.pr_quality import gate_log_summary

    summary = gate_log_summary(Path(args.path) if getattr(args, "path", "") else None)
    if getattr(args, "json", False):
        logger.info(json.dumps(summary, ensure_ascii=False))
        return summary
    rate = summary["pass_rate"]
    logger.info(
        "出闸记录：%d 次尝试，过闸 %d，被挡 %d，过闸率 %s",
        summary["attempts"], summary["passed"], summary["blocked"],
        "未知（还没有尝试）" if rate is None else f"{rate * 100:.1f}%",
    )
    if summary["codes"]:
        logger.info("判定码分布：")
        for code, count in sorted(summary["codes"].items(), key=lambda kv: (-kv[1], kv[0])):
            logger.info("  %s × %d", code, count)
    if summary["by_repo"]:
        top = sorted(summary["by_repo"].items(), key=lambda kv: (-kv[1], kv[0]))[:10]
        logger.info("尝试最多的仓库：%s", "，".join(f"{r}×{c}" for r, c in top))
    return summary


async def run_block_repo_command(args):
    """屏蔽一个仓库/组织：之后分析阶段即跳过。"""
    from src.web3_typo_hunter.core.repo_blocklist import block

    entry = block(args.target, reason=args.reason or None, days=args.days)
    logger.info("已屏蔽: %s", json.dumps(entry, ensure_ascii=False))
    return entry


async def run_unblock_repo_command(args):
    """解除屏蔽。"""
    from src.web3_typo_hunter.core.repo_blocklist import unblock

    removed = unblock(args.target)
    logger.info("已解除屏蔽 %s（移除 %s 条）", args.target, removed)
    return {"removed": removed}


async def run_blocked_repos_command(args):
    """列出当前屏蔽项。"""
    from src.web3_typo_hunter.core.repo_blocklist import list_blocks

    entries = list_blocks()
    logger.info("当前屏蔽项 %s 条: %s", len(entries), json.dumps(entries, ensure_ascii=False))
    return {"count": len(entries), "blocks": entries}


async def run_optin_repo_command(args):
    """显式允许向一个别人的仓库提 PR。"""
    from src.web3_typo_hunter.core.contribution_scope import add_optin

    entry = add_optin(args.target, reason=args.reason or None, days=args.days)
    logger.info("已加入提交白名单: %s", json.dumps(entry, ensure_ascii=False))
    return entry


async def run_optout_repo_command(args):
    """撤销某个仓库的 opt-in。"""
    from src.web3_typo_hunter.core.contribution_scope import remove_optin

    removed = remove_optin(args.target)
    logger.info("已撤销 %s 的提交白名单（移除 %s 条）", args.target, removed)
    return {"removed": removed}


async def run_optin_repos_command(args):
    """列出当前允许提交的外部仓库（opt-in 账本 + config 白名单）。"""
    from src.web3_typo_hunter.core.contribution_scope import (
        allowed_external_repos,
        optin_path,
        _read_jsonl,
    )

    entries = _read_jsonl(optin_path())
    from_config = allowed_external_repos()
    logger.info("opt-in %s 条（config 白名单 %s 条）: %s",
                len(entries), len(from_config), json.dumps(entries, ensure_ascii=False))
    return {"count": len(entries), "optin": entries, "config_allowlist": from_config}


async def run_contribution_scope_command(args):
    """判定某个仓库现在能不能提交（走 GitHub 真实 push 权限，不是 owner 名匹配）。"""
    from src.web3_typo_hunter.core.contributable_repos import describe

    described = describe(args.target)
    logger.info("提交范围判定 %s: %s", args.target,
                json.dumps(described["decision"], ensure_ascii=False))
    logger.info("清单来源=%s，可写仓 %s 个（%s）", described["writable_source"],
                described["writable_count"], json.dumps(_tier_text(), ensure_ascii=False))
    return described


def _tier_text() -> dict:
    from src.web3_typo_hunter.core.contributable_repos import tiers

    return tiers()


async def run_contributable_repos_command(args):
    """这一轮最值得看的可写仓：星标 + 历史战绩 + 清单来源，只读。"""
    from src.web3_typo_hunter.core.contributable_repos import suggested_repos

    view = suggested_repos(limit=args.limit, min_stars=args.min_stars)
    if getattr(args, "json", False):
        logger.info(json.dumps(view, ensure_ascii=False))
        return view
    source = view["source"]
    if source in {"disabled", "error"}:
        logger.info("可写清单不可用（来源=%s）：打开 TYPOMASTER_WRITABLE_CHECK 开关或配置 token 后重试。",
                    source)
        return view
    logger.info("可写清单来源=%s，共 %s 个仓（%s）", source, view["count"],
                json.dumps(view["tiers"], ensure_ascii=False))
    logger.info("%-52s %6s %6s %6s %6s", "仓库", "星标", "合并", "被拒", "待审")
    for row in view["repos"]:
        logger.info("%-52s %6d %6d %6d %6d", row["repo"], row["stars"],
                    row["merged"], row["rejected"], row["pending"])
    if not view["repos"]:
        logger.info("（没有可列出的可写仓：清单为空，或被 --min-stars 过滤掉了）")
    return view


async def run_capabilities_command(args):
    """执行 capabilities 命令"""
    logger.info("=== Type Agent 能力矩阵 ===")

    coordinator = CoordinatorAgent(github_token=getattr(args, "token", None))
    await coordinator.initialize()
    try:
        result = await coordinator.process_task({"type": "get_capabilities"})
        logger.info("能力: %s", json.dumps(result, ensure_ascii=False))
        return result
    finally:
        await coordinator.stop()


async def main_async():
    """异步主函数"""
    args = parse_args()

    # 根据命令执行相应操作
    if args.command == "find":
        await run_find_command(args)
    elif args.command == "scan":
        await run_scan_command(args)
    elif args.command == "process":
        await run_process_command(args)
    elif args.command == "llm-check":
        await run_llm_check_command()
    elif args.command == "capabilities":
        await run_capabilities_command(args)
    # New Phase 2 & 3 commands
    elif args.command == "translate":
        await run_translate_command(args)
    elif args.command == "find-issues":
        await run_find_issues_command(args)
    elif args.command == "find-contributions":
        await run_find_contributions_command(args)
    elif args.command == "autopilot":
        # 处理函数定义在本函数之后，延迟绑定，避免 NameError。
        await globals()["run_autopilot_command"](args)
    elif args.command == "block-repo":
        await run_block_repo_command(args)
    elif args.command == "unblock-repo":
        await run_unblock_repo_command(args)
    elif args.command == "blocked-repos":
        await run_blocked_repos_command(args)
    elif args.command == "optin-repo":
        await run_optin_repo_command(args)
    elif args.command == "optout-repo":
        await run_optout_repo_command(args)
    elif args.command == "optin-repos":
        await run_optin_repos_command(args)
    elif args.command == "contribution-scope":
        await run_contribution_scope_command(args)
    elif args.command == "contributable-repos":
        await run_contributable_repos_command(args)
    elif args.command == "check-pr":
        await run_check_pr_command(args)
    elif args.command == "dead-links":
        await run_dead_links_command(args)
    elif args.command == "metrics":
        await run_metrics_command(args)
    elif args.command == "backfill-prs":
        await run_backfill_prs_command(args)
    elif args.command == "gate-log":
        await run_gate_log_command(args)
    elif args.command == "candidates":
        await run_candidates_command(args)
    else:
        logger.error(f"未知命令: {args.command}")


def main():
    """主函数"""
    try:
        asyncio.run(main_async())
    except KeyboardInterrupt:
        logger.info("\n操作已中断")
        sys.exit(1)
    except Exception as e:
        logger.error(f"执行过程中出错: {str(e)}")
        import traceback
        traceback.print_exc()
        sys.exit(1)


# ============================================================================
# Phase 2 & 3 New Command Handlers
# ============================================================================

async def run_translate_command(args):
    """执行 translate 命令"""
    logger.info("=== 翻译文档 ===")
    logger.info(f"仓库: {args.repo}, 目标语言: {args.target_lang}")

    coordinator = CoordinatorAgent(github_token=args.token)
    await coordinator.initialize()
    await coordinator.start()

    try:
        result = await coordinator.process_task({
            "type": "translate_document",
            "repo": args.repo,
            "target_lang": args.target_lang
        })

        if result.get("success"):
            logger.info(f"✅ 翻译成功!")
            logger.info(f"目标文件: {result.get('target_filename')}")
            # 保存翻译内容到文件
            output_file = f"{args.repo.replace('/', '_')}_README.{args.target_lang}.md"
            with open(output_file, 'w', encoding='utf-8') as f:
                f.write(result.get("translated_content", ""))
            logger.info(f"翻译内容已保存到: {output_file}")
        else:
            logger.error(f"❌ 翻译失败: {result.get('error')}")

    finally:
        await coordinator.stop()


async def run_find_issues_command(args):
    """执行 find-issues 命令"""
    logger.info("=== 查找 Issues ===")
    logger.info(f"仓库: {args.repo}, 限制: {args.limit}")

    coordinator = CoordinatorAgent(github_token=args.token)
    await coordinator.initialize()
    await coordinator.start()

    try:
        result = await coordinator.process_task({
            "type": "find_issues",
            "repo": args.repo,
            "limit": args.limit
        })

        if result.get("success"):
            issues = result.get("issues", [])
            logger.info(f"✅ 找到 {len(issues)} 个 Issues")

            # 输出推荐的 Issues
            recommended = [i for i in issues if i.get("recommended")]
            if recommended:
                logger.info(f"\n⭐ 推荐 Issues ({len(recommended)} 个):")
                for issue in recommended[:10]:
                    analysis = issue.get("analysis", {})
                    logger.info(f"  #{issue['issue_number']}: {issue['title']}")
                    logger.info(f"     难度: {analysis.get('difficulty', 'unknown')}, 分数: {issue.get('score', 0)}")
        else:
            logger.error(f"❌ 查找失败: {result.get('error')}")

    finally:
        await coordinator.stop()


async def run_autopilot_command(args):
    """搜索、评分、修 typo，并在显式要求时提 PR。"""
    from src.web3_typo_hunter.core import ContributionOrchestrator, GitHubClient
    from src.web3_typo_hunter.core.github_client import resolve_github_token

    token = resolve_github_token(getattr(args, "token", None))
    if not token:
        logger.error("缺少 GitHub token：传 --token、设置 GITHUB_TOKEN，或先 gh auth login")
        raise SystemExit(1)

    if args.interval > 0:
        from src.web3_typo_hunter.core.autopilot_loop import run_forever
        logger.info("进入常驻循环 interval=%s max_runs=%s", args.interval, args.max_runs)
        # 信号只能在主线程注册。放进线程池会在第一轮搜索前抛 ValueError 并退出。
        run_forever(args)
        return {"success": True, "loop": True}

    kinds = [part.strip() for part in args.kinds.split(",") if part.strip()]
    languages = [part.strip() for part in args.languages.split(",") if part.strip()]
    logger.info(
        "=== Autopilot === dry_run=%s days=%s min_stars=%s limit=%s max_prs=%s kinds=%s",
        not args.create_pr, args.days, args.min_stars, args.search_limit, args.max_prs, kinds,
    )
    orch = ContributionOrchestrator(github_client=GitHubClient(token=token))
    result = await asyncio.to_thread(
        lambda: orch.run_autopilot(
            days=args.days,
            min_stars=args.min_stars,
            search_limit=args.search_limit,
            max_prs=args.max_prs,
            create_pr=args.create_pr,
            min_score=args.min_score,
            query=args.query or None,
            languages=languages,
            kinds=kinds,
        )
    )
    logger.info("Autopilot 结果: %s", json.dumps(result, ensure_ascii=False))
    return result


async def run_find_contributions_command(args):
    """执行 find-contributions 命令"""
    logger.info("=== 批量查找贡献机会 ===")
    logger.info(f"仓库列表: {', '.join(args.repos)}")

    coordinator = CoordinatorAgent(github_token=args.token)
    await coordinator.initialize()
    await coordinator.start()

    try:
        result = await coordinator.process_task({
            "type": "batch_find_contributions",
            "repos": args.repos,
            "limit": args.limit
        })

        if result.get("success"):
            opportunities = result.get("opportunities", [])
            logger.info(f"✅ 找到 {len(opportunities)} 个贡献机会")

            # 输出前10个机会
            for i, opp in enumerate(opportunities[:10], 1):
                logger.info(f"\n{i}. {opp['repo_name']} - Issue #{opp['issue_number']}")
                logger.info(f"   标题: {opp['issue_title']}")
                logger.info(f"   综合评分: {opp['composite_score']}")
                logger.info(f"   空投潜力: {opp['airdrop_potential']}")
                logger.info(f"   推荐度: {opp['recommendation']}")
        else:
            logger.error(f"❌ 查找失败: {result.get('error')}")

    finally:
        await coordinator.stop()


if __name__ == "__main__":
    main()
