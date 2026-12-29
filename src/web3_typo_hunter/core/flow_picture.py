"""把一次 autopilot 结果渲染成简体中文成品样子。不访问网络。"""

from __future__ import annotations

import re
from typing import Any, Mapping, Optional

_TOKEN = re.compile(r"(?:ghp_|gho_|ghs_|github_pat_|sk-)[A-Za-z0-9_]+")
_GENERIC_FAILURES = {"code search failed", "issue search failed", "pull request failed"}


def render_autopilot_picture(result: Mapping[str, Any], *, command: str, exit_code: int) -> str:
    """读取结果对象里的字段，生成可留在项目里的跑通样子。"""
    if not isinstance(result, Mapping):
        raise TypeError("result must be a mapping")

    dry_run = result.get("dry_run")
    prs_created = result.get("prs_created")
    lines = [
        "# 第一阶段流程跑通样子",
        "",
        "以下字段来自这一次 CLI autopilot 捕获到的结果。",
        "",
    ]
    if dry_run is True and prs_created == 0:
        lines.extend(
            [
                "这次运行不创建 pull request，也不做任何远程写入。",
                "",
            ]
        )
    elif dry_run is False and isinstance(prs_created, int) and not isinstance(prs_created, bool) and prs_created > 0:
        lines.extend(
            [
                f"这次运行创建了 {prs_created} 个 pull request。",
                "",
            ]
        )
    lines.extend(
        [
            f"- 命令：{command}",
            f"- 退出码：{exit_code}",
            f"- success：{_plain(result.get('success'))}",
            f"- dry_run：{_plain(dry_run)}",
            f"- prs_created：{_plain(prs_created)}",
        ]
    )
    stated = _failure_reason(result) if result.get("success") is False else None
    error = result.get("error")
    if stated is not None and (error is None or str(error).strip() in _GENERIC_FAILURES):
        lines.append(f"- error：{stated}")
    elif error is not None:
        lines.append(f"- error：{_plain(error)}")
    lines.append("")

    hit = _hit(result)
    if result.get("success") is False:
        lines.extend(["## 失败", "", f"- 原因：{_failure_reason(result)}"])
        if hit:
            lines.extend(
                [
                    f"- 仓库：{hit['repo']}",
                    f"- 路径：{hit['path']}",
                    f"- 错词：{hit['typo']}",
                    f"- star：{_plain(hit['stars'])}",
                ]
            )
            if hit.get("pr_url"):
                lines.append(f"- PR：{hit['pr_url']}")
        lines.append("")
    elif hit:
        lines.extend(
            [
                "## 命中",
                "",
                f"- 仓库：{hit['repo']}",
                f"- 路径：{hit['path']}",
                f"- 错词：{hit['typo']}",
                f"- star：{_plain(hit['stars'])}",
            ]
        )
        if hit.get("pr_url"):
            lines.append(f"- PR：{hit['pr_url']}")
        if hit.get("reason") is not None:
            lines.append(f"- reason：{hit['reason']}")
        lines.append("")
    else:
        lines.extend(["## 没有达标命中", ""])
        reason = _empty_reason(result)
        if reason is not None:
            lines.append(f"- reason：{reason}")
        lines.append("")

    attempts = result.get("attempts")
    if isinstance(attempts, list) and attempts:
        lines.extend(["## 各次尝试", ""])
        for attempt in attempts:
            if not isinstance(attempt, Mapping):
                continue
            kind = attempt.get("kind") or "unknown"
            bits = []
            for key in ("repo", "path", "typo", "stars", "reason", "error", "message", "success", "pr_created", "pr_url"):
                if key in attempt and attempt.get(key) is not None:
                    bits.append(f"{key}={_plain(attempt.get(key))}")
            lines.append(f"- {kind}：" + "，".join(bits))
        lines.append("")

    return _TOKEN.sub("[redacted]", "\n".join(lines).rstrip() + "\n")


def _plain(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if value is None:
        return "null"
    return str(value)


def _typo_attempt(result: Mapping[str, Any]) -> Optional[Mapping[str, Any]]:
    attempts = result.get("attempts")
    if not isinstance(attempts, list):
        return None
    for attempt in attempts:
        if isinstance(attempt, Mapping) and attempt.get("kind") == "typo":
            return attempt
    return None


def _known_stars(value: Any) -> Optional[int]:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        return int(value)
    if isinstance(value, str) and value.strip().isdigit():
        return int(value.strip())
    return None


def _hit(result: Mapping[str, Any]) -> Optional[dict]:
    sources = []
    attempt = _typo_attempt(result)
    if attempt is not None:
        sources.append(attempt)
    sources.append(result)
    for source in sources:
        repo = source.get("repo")
        path = source.get("path")
        typo = source.get("typo")
        stars = _known_stars(source.get("stars"))
        if (
            isinstance(repo, str)
            and repo
            and isinstance(path, str)
            and path
            and isinstance(typo, str)
            and typo
            and stars is not None
        ):
            return {
                "repo": repo,
                "path": path,
                "typo": typo,
                "stars": stars,
                "reason": source.get("reason"),
                "pr_url": source.get("pr_url"),
            }
    return None


def _failure_reason(result: Mapping[str, Any]) -> str:
    """优先用提交结果里的 GitHub 原文。笼统的 code search failed 不盖过它。"""
    attempt = _typo_attempt(result)
    specific = []
    if attempt is not None:
        for key in ("message", "reason", "error"):
            value = attempt.get(key)
            if value and str(value).strip() not in _GENERIC_FAILURES and str(value) not in specific:
                specific.append(str(value))
    if specific:
        return "；".join(specific)
    error = result.get("error")
    if error:
        return str(error)
    if result.get("reason"):
        return str(result["reason"])
    return "未写明"


def _empty_reason(result: Mapping[str, Any]) -> Optional[str]:
    attempt = _typo_attempt(result)
    if attempt is not None and attempt.get("reason"):
        return str(attempt["reason"])
    if result.get("reason"):
        return str(result["reason"])
    if result.get("error"):
        return str(result["error"])
    return None
