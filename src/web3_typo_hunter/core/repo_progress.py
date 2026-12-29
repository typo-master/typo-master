"""
Repo Progress — 按仓库、按“蹭点类型”记住我们做到哪一步了。

为什么要分类型？一个仓库的 typo 可能被合并了，但 bug 修复可能还没试过；
用户也可能只想在一个仓库里做文档类贡献。把进度按 (repo, kind) 记录，
才能回答“这个仓库我们动过没有 / 到哪一步了”，并支持“只做某一个维度”。

状态机（每个 repo+kind 一条）::

    not_started → analyzed → attempted → pr_open → merged / rejected / skipped

- ``analyzed``：看过（扫描/评分），没动手
- ``attempted``：尝试修复但没成功提交（如无安全改动、无命中）
- ``pr_open``：提了 PR 还在评审
- ``merged`` / ``rejected``：有了最终结果
- ``skipped``：主动放弃（维护者不欢迎 / 无痕量收益等）

账本 ``data/repo_progress.jsonl``，追加写。读取时按 repo+kind 折叠成最新状态。
同时复用了 PR 记忆库（``pr_memory``）里更权威的 PR 级状态，二者不冲突：
这里记“进展到哪一步”，pr_memory 记“PR 是否被拒/是否要冷却”。
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

# 支持的分析维度。typo 之外逐步补齐 bug / security。
KINDS = ("typo", "bug", "security", "docs", "issue")

STAGES = (
    "not_started",
    "analyzed",
    "attempted",
    "pr_open",
    "merged",
    "rejected",
    "skipped",
)


def project_root() -> Path:
    return Path(__file__).resolve().parents[3]


def discover_root() -> Path:
    return project_root()


def progress_path() -> Path:
    """进度账本，跟随 pr_history 账本目录以便测试隔离。"""
    try:
        from . import pr_history

        ledger = getattr(pr_history, "LEDGER_PATH", None)
        if ledger is not None:
            return Path(ledger).parent / "repo_progress.jsonl"
    except Exception:  # pragma: no cover
        pass
    return discover_root() / "data" / "repo_progress.jsonl"


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _read_jsonl(path: Path) -> List[Dict[str, Any]]:
    if not path.is_file():
        return []
    rows: List[Dict[str, Any]] = []
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return []
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(row, dict):
            rows.append(row)
    return rows


@dataclass
class ProgressEntry:
    repo: str
    kind: str
    stage: str
    note: Optional[str] = None
    findings: int = 0
    pr_url: Optional[str] = None
    recorded_at: str = field(default_factory=_now_iso)

    def as_dict(self) -> Dict[str, Any]:
        return {
            "repo": self.repo,
            "kind": self.kind,
            "stage": self.stage,
            "note": self.note,
            "findings": self.findings,
            "pr_url": self.pr_url,
            "recorded_at": self.recorded_at,
        }


def record_progress(
    repo: str,
    kind: str,
    stage: str,
    *,
    note: Optional[str] = None,
    findings: int = 0,
    pr_url: Optional[str] = None,
) -> None:
    """记录一次进展。repo 形如 ``owner/name``，kind 见 ``KINDS``。"""
    if not isinstance(repo, str) or "/" not in repo:
        return
    if kind not in KINDS or stage not in STAGES:
        return
    path = progress_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    entry = ProgressEntry(repo=repo, kind=kind, stage=stage, note=note,
                          findings=max(0, int(findings)), pr_url=pr_url)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(entry.as_dict(), ensure_ascii=False) + "\n")


def repo_progress(repo: str) -> Dict[str, Any]:
    """折叠出一个仓库所有维度的最新进展。

    Returns:
        {"repo": ..., "kinds": {kind: {stage, note, findings, pr_url, recorded_at}},
         "any_attempted": bool, "any_merged": bool, "any_rejected": bool}
    """
    result: Dict[str, Any] = {
        "repo": repo, "kinds": {}, "any_attempted": False,
        "any_merged": False, "any_rejected": False,
    }
    for row in _read_jsonl(progress_path()):
        if row.get("repo") != repo:
            continue
        kind = row.get("kind")
        if kind not in KINDS:
            continue
        result["kinds"][kind] = {
            "stage": row.get("stage"),
            "note": row.get("note"),
            "findings": row.get("findings", 0),
            "pr_url": row.get("pr_url"),
            "recorded_at": row.get("recorded_at"),
        }
    for info in result["kinds"].values():
        if info["stage"] in {"attempted", "pr_open", "merged", "rejected"}:
            result["any_attempted"] = True
        if info["stage"] == "merged":
            result["any_merged"] = True
        if info["stage"] == "rejected":
            result["any_rejected"] = True
    return result


def attempted_repos(kinds: Optional[List[str]] = None) -> List[str]:
    """我们已经动手过（attempted/pr_open/merged/rejected）的仓库。"""
    wanted = set(kinds or KINDS)
    repos = set()
    for row in _read_jsonl(progress_path()):
        if row.get("kind") not in wanted:
            continue
        if row.get("stage") in {"attempted", "pr_open", "merged", "rejected"}:
            repos.add(row.get("repo"))
    return sorted(r for r in repos if isinstance(r, str))


def should_open_pr(repo: str, kind: str) -> Optional[str]:
    """在决定对某仓库的某维度提 PR 前，检查是否已经做过、做到哪一步。

    返回跳过原因；None 表示可以继续。只拦“这个维度已经有过结果/正在评审”，
    不拦“刚看过但没动手”的仓库——那种情况鼓励再试一次。
    """
    mem = repo_progress(repo).get("kinds", {}).get(kind)
    if not mem:
        return None
    if mem.get("stage") == "pr_open":
        return f"{kind}: a pull request is already open for this repo"
    if mem.get("stage") == "merged":
        return f"{kind}: a {kind} pull request was already merged here"
    if mem.get("stage") == "rejected":
        return f"{kind}: an earlier {kind} pull request was rejected here"
    return None


__all__ = [
    "KINDS",
    "STAGES",
    "ProgressEntry",
    "progress_path",
    "record_progress",
    "repo_progress",
    "attempted_repos",
    "should_open_pr",
]
