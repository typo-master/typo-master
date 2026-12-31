#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""把 PR 账本聚合成"值不值得继续这么干"的指标。

产品唯一核心指标是「合并且被维护者认为有价值的 PR / 提交的 PR」，
见 ``docs/design/2026-12-30-pr-quality-metric.md`` §2。但历史 autopilot 汇报
只报 ``prs_created``——提了多少条，不问结果，于是 2026 年那批 46 条模板 PR
关掉 40 条、36 条连评论都没有，却一直看起来"在产出"。

这里只做计数，不查网络、不改账本：

- **合并率**分母是**已终结**的 PR（merged + rejected + blocked），不是全部提交。
  还在评审的 PR 结果未知，混进分母会让合并率随提交量被稀释，"多提几条"看起来像
  "变好了"，正是要避免的自欺。
- **维护者负反馈率**只算"被拒且带评论"的，静默关闭不计——静默关闭是对方的默认
  拒绝方式，但拿不到原因，无法据此改文案。
- **体量**优先用 ``files_changed``；账本里没有 ``typos_fixed`` 字段，所以不做猜测。
- 空账本返回 ``None`` 而不是 ``0.0``：没有数据 != 零合并率。
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Iterable, List, Optional

#: 已经有结果的状态。created/open/unknown 都还算"待评审"。
FINAL_STATUSES = {"merged", "rejected", "blocked"}
#: 未终结的状态（PR 还在，不知道结果）。
PENDING_STATUSES = {"created", "open", "unknown"}
#: 与 pr_memory._status_rank 同序，用于把同一 PR 的多行收敛成终态。
_STATUS_RANK = {"created": 0, "open": 0, "unknown": 0, "merged": 1, "rejected": 2, "blocked": 3}


def _parse_time(value: Any) -> Optional[datetime]:
    """解析账本里的 ISO 时间；解析失败返回 None（该行不进时间窗口/月份分组）。"""
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _entry_key(row: Dict[str, Any]) -> str:
    """同一 PR 的多次回查要归并成一条。

    有 PR 地址就用地址（唯一）；没有地址的历史行（旧账本）用
    repo/path/typo/时间拼一个键，至少不会把不同 PR 误并。
    """
    url = row.get("pr_url")
    if isinstance(url, str) and url.strip():
        return url.strip()
    return "|".join(str(row.get(key) or "") for key in ("repo", "path", "typo", "recorded_at"))


_EPOCH = datetime.min.replace(tzinfo=timezone.utc)


def _stamp(row: Dict[str, Any]) -> datetime:
    """行的排序时间。没有/解析不了时间的行视为最早，避免除零或乱序。"""
    return _parse_time(row.get("recorded_at")) or _EPOCH


def _sorted_rows(rows: Iterable[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """按时间升序，让"后来的状态"排在后面。"""
    materialized = [row for row in rows if isinstance(row, dict)]
    return sorted(materialized, key=_stamp)


def _merge_rows(entries: List[Dict[str, Any]]) -> Dict[str, Any]:
    """把一个 PR 的多行合并成终态快照。

    状态取 rank 最高的那行（blocked > rejected > merged > created/open）；
    comments / files_changed 取最大值，避免后来的状态行把体量清零。
    """
    status = ""
    rank = -1
    comments = 0
    files_changed = 0
    reason: Optional[str] = None
    kind = ""
    repo = ""
    title: Optional[str] = None
    for row in entries:
        row_status = str(row.get("status") or "unknown").lower()
        row_rank = _STATUS_RANK.get(row_status, 0)
        if row_rank > rank:
            rank = row_rank
            status = row_status
            reason = row.get("reason") if row.get("reason") else reason
        comments = max(comments, int(row.get("comments") or 0))
        files_changed = max(files_changed, int(row.get("files_changed") or 0))
        kind = kind or str(row.get("kind") or "")
        repo = repo or str(row.get("repo") or "")
        title = title or (str(row.get("title")) if row.get("title") else None)
    if not status:
        status = "unknown"
    return {
        "status": status,
        "repo": repo,
        "kind": kind or "typo",
        "title": title,
        "comments": comments,
        "files_changed": files_changed,
        "reason": reason,
    }


def _rate(numerator: int, denominator: int) -> Optional[float]:
    """分母为 0 时返回 None：没有样本不等于 0%。"""
    if denominator <= 0:
        return None
    return round(numerator / denominator, 4)


def is_duplicate_pair(key: Dict[str, Any]) -> bool:
    """反指标：同一 (repo, 文件, 错词) 被重复提交。"""
    return bool(key.get("repo") and key.get("path") and key.get("typo"))


def aggregate(
    rows: Iterable[Dict[str, Any]],
    *,
    days: Optional[int] = None,
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    """把账本行聚合成分类型、分月份的价值指标。

    Args:
        rows: ``pr_memory`` 账本行（每次提交/回查一行）。
        days: 只统计最近 N 天（按 ``recorded_at``）；None = 全量。
        now: 窗口的"现在"，测试注入固定时间用。

    Returns:
        见模块 docstring；同一 PR 的多行先归并再统计。
    """
    moment = now or datetime.now(timezone.utc)
    if isinstance(moment, datetime) and moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    cutoff = moment - timedelta(days=int(days)) if days else None

    entries: Dict[str, List[Dict[str, Any]]] = {}
    for row in _sorted_rows(rows):
        stamped = _parse_time(row.get("recorded_at"))
        if cutoff is not None and stamped is not None and stamped < cutoff:
            continue
        entries.setdefault(_entry_key(row), []).append(row)

    prs: List[Dict[str, Any]] = []
    for grouped in entries.values():
        merged = _merge_rows(grouped)
        # 月份分组用这一组里最晚的时间，保证 created→merged 落在正确的月份。
        stamps = [stamp for stamp in (_parse_time(row.get("recorded_at")) for row in grouped) if stamp]
        merged["month"] = max(stamps).strftime("%Y-%m") if stamps else None
        prs.append(merged)

    counts = {"merged": 0, "rejected": 0, "blocked": 0, "pending": 0}
    for pr in prs:
        status = pr["status"]
        if status in FINAL_STATUSES:
            counts[status] = counts.get(status, 0) + 1
        else:
            counts["pending"] += 1
    terminal = counts["merged"] + counts["rejected"] + counts["blocked"]

    # 维护者负反馈 = 被拒且留下评论（静默关闭拿不到原因，单独看）。
    commented_rejections = sum(1 for pr in prs if pr["status"] == "rejected" and pr["comments"] > 0)
    silent_rejections = sum(1 for pr in prs if pr["status"] == "rejected" and pr["comments"] <= 0)

    sized = [pr["files_changed"] for pr in prs if pr["files_changed"] > 0]
    avg_files = round(sum(sized) / len(sized), 2) if sized else None

    # 反指标：同一 (repo, path, typo) 出现多次。用原始行统计，因为归并后 path/typo 会丢。
    pairs: Dict[str, int] = {}
    for row in _sorted_rows(rows):
        stamped = _parse_time(row.get("recorded_at"))
        if cutoff is not None and stamped is not None and stamped < cutoff:
            continue
        pair = {
            "repo": row.get("repo"),
            "path": row.get("path"),
            "typo": row.get("typo"),
        }
        if not is_duplicate_pair(pair):
            continue
        key = "|".join(str(pair[name]) for name in ("repo", "path", "typo"))
        pairs[key] = pairs.get(key, 0) + 1

    by_kind: Dict[str, Dict[str, Any]] = {}
    for pr in prs:
        bucket = by_kind.setdefault(pr["kind"], {"prs": 0, "merged": 0, "rejected": 0})
        bucket["prs"] += 1
        if pr["status"] in ("merged", "rejected"):
            bucket[pr["status"]] += 1
    for bucket in by_kind.values():
        bucket["merge_rate"] = _rate(bucket["merged"], bucket["merged"] + bucket["rejected"])

    by_month: Dict[str, Dict[str, Any]] = {}
    for pr in prs:
        if not pr["month"]:
            continue
        bucket = by_month.setdefault(pr["month"], {"prs": 0, "merged": 0, "rejected": 0})
        bucket["prs"] += 1
        if pr["status"] in ("merged", "rejected"):
            bucket[pr["status"]] += 1
    for bucket in by_month.values():
        bucket["merge_rate"] = _rate(bucket["merged"], bucket["merged"] + bucket["rejected"])

    return {
        "window_days": int(days) if days else None,
        "prs": len(prs),
        "merged": counts["merged"],
        "rejected": counts["rejected"],
        "blocked": counts["blocked"],
        "pending": counts["pending"],
        "terminal": terminal,
        "merge_rate": _rate(counts["merged"], terminal),
        "maintainer_negative_rate": _rate(commented_rejections, terminal),
        "silent_rejection_rate": _rate(silent_rejections, terminal),
        "blocked_rate": _rate(counts["blocked"], terminal),
        "commented_rejections": commented_rejections,
        "silent_rejections": silent_rejections,
        "duplicate_submissions": sum(1 for count in pairs.values() if count > 1),
        "avg_files_changed": avg_files,
        "by_kind": by_kind,
        "by_month": by_month,
    }


def summarize(*, days: Optional[int] = None, now: Optional[datetime] = None) -> Dict[str, Any]:
    """读本机真实账本（``pr_memory`` 的 jsonl + 旧账本的 rejected 行）并聚合。"""
    from . import pr_memory

    return aggregate(pr_memory._all_rows(), days=days, now=now)


def _percent(value: Optional[float]) -> str:
    return "—（无已终结样本）" if value is None else f"{value * 100:.1f}%"


def _number(value: Optional[float]) -> str:
    return "—" if value is None else str(value)


def format_report(summary: Dict[str, Any]) -> str:
    """把聚合结果排成一段可读文本。口径写在最后，避免被误读。"""
    window = summary.get("window_days")
    lines = [
        f"PR 价值指标（窗口：{'全量' if not window else f'最近 {window} 天'}）",
        f"  提交过 PR：{summary.get('prs', 0)}",
        f"  已终结：{summary.get('terminal', 0)}"
        f"（合并 {summary.get('merged', 0)} / 被拒 {summary.get('rejected', 0)}"
        f" / 拉黑 {summary.get('blocked', 0)}）",
        f"  待评审：{summary.get('pending', 0)}",
        f"  合并率：{_percent(summary.get('merge_rate'))}",
        f"  维护者负反馈率：{_percent(summary.get('maintainer_negative_rate'))}"
        f"（被拒且有评论 {summary.get('commented_rejections', 0)} 条）",
        f"  静默关闭率：{_percent(summary.get('silent_rejection_rate'))}"
        f"（被拒且零评论 {summary.get('silent_rejections', 0)} 条）",
        f"  重复提交组数：{summary.get('duplicate_submissions', 0)}（应为 0）",
        f"  平均改动文件数：{_number(summary.get('avg_files_changed'))}",
    ]
    by_kind = summary.get("by_kind") or {}
    if by_kind:
        lines.append("  按类型：")
        for kind, bucket in sorted(by_kind.items()):
            lines.append(
                f"    {kind}: {bucket['prs']} 条，合并 {bucket['merged']}，"
                f"被拒 {bucket['rejected']}，合并率 {_percent(bucket['merge_rate'])}"
            )
    lines.append(
        "口径：合并率分母是已终结（合并+被拒+拉黑），待评审的 PR 不算分母；"
        "没有样本时显示「—」而不是 0%。"
    )
    return "\n".join(lines)


def dumps(summary: Dict[str, Any]) -> str:
    return json.dumps(summary, ensure_ascii=False, indent=2, sort_keys=True)


__all__ = [
    "FINAL_STATUSES",
    "PENDING_STATUSES",
    "aggregate",
    "summarize",
    "format_report",
    "dumps",
]
