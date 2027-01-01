"""候选视图：把「接战绩前 vs 接战绩后」的排名变化摆到人面前。

拆开来看，T11 之后排序一共有两个分数来源：

- 旧排名：``rank_typo_candidates(candidates, outcomes={})`` —— 不看战绩；
- 新排名：``rank_typo_candidates(candidates)`` —— 自动读账本，按 ``history_factor`` 加权。

单看任何一边都看不出「这个仓为什么会动」，而这个视图把两边并排放、给出每位
仓库的 ``delta`` 和权重，让干跑结论可以被别人照着复核。只读：不写账本、不提交 PR。
"""

from __future__ import annotations

import json
from typing import Any, Dict, List, Optional

from . import pr_memory
from .pr_quality import rank_typo_candidates


def _read_outcomes() -> Dict[str, Dict[str, int]]:
    """读仓级战绩；任何失败都按「无战绩」处理（视图不能被账本拖挂）。"""
    try:
        return dict(pr_memory.outcome_by_repo() or {})
    except Exception:
        return {}


def build_candidate_view(
    candidates: List[Dict[str, Any]],
    *,
    outcomes: Optional[Dict[str, Dict[str, int]]] = None,
) -> Dict[str, Any]:
    """同一批候选的「旧排名 / 新排名」并排视图。

    ``outcomes`` 不传时自动读账本；显式传 ``{}`` 表示「没有任何战绩」，此时新旧
    排名必然一致（这是干跑对比的开关）。
    """
    history = outcomes if outcomes is not None else _read_outcomes()

    old = rank_typo_candidates(list(candidates), outcomes={})
    new = rank_typo_candidates(list(candidates), outcomes=history)
    old_scores = {item["repo"]: item for item in old}

    rows: List[Dict[str, Any]] = []
    for rank, item in enumerate(new, start=1):
        repo = str(item.get("repo") or "")
        before = old_scores.get(repo) or {}
        old_rank = [i["repo"] for i in old].index(repo) + 1 if before else None
        reasons = item.get("rank_reasons") or {}
        delta = (old_rank - rank) if old_rank is not None else None
        rows.append({
            "repo": repo,
            "rank": rank,
            "old_rank": old_rank,
            "delta": delta,
            "rank_score": item.get("rank_score"),
            "old_rank_score": before.get("rank_score"),
            "history_factor": reasons.get("history_factor"),
            "merged": reasons.get("merged", 0),
            "rejected": reasons.get("rejected", 0),
            "value_score": item.get("value_score"),
            "value_grade": item.get("value_grade"),
        })

    promoted = sum(1 for row in rows if (row["delta"] or 0) > 0)
    demoted = sum(1 for row in rows if (row["delta"] or 0) < 0)
    return {
        "candidates": rows,
        "counts": {
            "candidates": len(rows),
            "promoted": promoted,
            "demoted": demoted,
            "unchanged": len(rows) - promoted - demoted,
        },
        "history_repo_count": len(history or {}),
    }


def format_candidate_view(view: Dict[str, Any]) -> str:
    """给人看的文本版：先给结论，再逐仓列出升/降位数与权重。"""
    counts = view.get("counts") or {}
    lines = [
        f"候选视图：{counts.get('candidates', 0)} 个候选，"
        f"升 {counts.get('promoted', 0)} / 降 {counts.get('demoted', 0)} / "
        f"不动 {counts.get('unchanged', 0)}；账本内有战绩的仓 {view.get('history_repo_count', 0)} 个",
    ]
    for row in view.get("candidates") or []:
        delta = row.get("delta") or 0
        if delta > 0:
            move = f"升 {delta} 位"
        elif delta < 0:
            move = f"降 {abs(delta)} 位"
        else:
            move = "不动"
        lines.append(
            f"  #{row['rank']} {row['repo']}  "
            f"{row.get('old_rank_score')} → {row.get('rank_score')}  "
            f"权重 {row.get('history_factor')}（合并 {row.get('merged')}/被拒 {row.get('rejected')}）  "
            f"{row.get('value_grade')}  {move}（旧第 {row.get('old_rank')} 名）"
        )
    return "\n".join(lines)


def dumps(view: Dict[str, Any]) -> str:
    return json.dumps(view, ensure_ascii=False)


__all__ = ["build_candidate_view", "format_candidate_view", "dumps"]
