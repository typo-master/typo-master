#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
core.repo_scorer — 可复用的"易蹭度"评分底座

旧实现的评分叫 airdrop_potential（空投潜力），偏离了"找容易被合并的 PR 机会"这一目标。
本底座改为统一评估"易蹭度"（蹭 PR 可行性），供 RepoFinder 和 ProjectDiscoveryAgent 共享，
消除两处重复的评分逻辑。

评分维度（0-100）：
  - PR 合并率（30%）：历史上 closed PR 被合并的比例，越高维护者越愿意合并外部 PR
  - 友好标签数（25%）：good-first-issue / help-wanted 等标签的 open issue 数量
  - 贡献指南（15%）：是否存在 CONTRIBUTING.md
  - 活跃度（15%）：最近更新时间，维护者是否还在
  - 社区规模（15%）：stars/forks，影响 PR 被看到的概率
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

from ..utils.logger import logger
from .github_client import GitHubClient


@dataclass
class ContributionFriendliness:
    """仓库蹭 PR 友好度评分。"""

    total_score: float = 0.0
    pr_acceptance_rate: float = 0.0
    friendly_label_count: int = 0
    has_contributing_guide: bool = False
    days_since_update: int = 0
    recent_merged_prs: int = 0
    signals: Dict[str, Any] = field(default_factory=dict)

    def as_dict(self) -> Dict[str, Any]:
        return {
            "contribution_friendliness_score": round(self.total_score, 1),
            "pr_acceptance_rate": round(self.pr_acceptance_rate, 3),
            "friendly_label_count": self.friendly_label_count,
            "has_contributing_guide": self.has_contributing_guide,
            "days_since_update": self.days_since_update,
            "recent_merged_prs": self.recent_merged_prs,
            "signals": self.signals,
        }


class RepoScorer:
    """统一的易蹭度评分器，所有选仓逻辑共享。"""

    def __init__(self, github_client: Optional[GitHubClient] = None):
        self.github = github_client or GitHubClient()
    def score(self, owner: str, repo: str, repo_info: Dict[str, Any] = None) -> ContributionFriendliness:
        """
        评估一个仓库的蹭 PR 友好度。

        Args:
            owner/repo: 仓库坐标
            repo_info: 可选的预取仓库信息，避免重复请求
        """
        repo_info = repo_info or self.github.get_repository(owner, repo)
        if not repo_info or (isinstance(repo_info, dict) and repo_info.get("message")):
            return ContributionFriendliness(signals={"error": "无法获取仓库信息"})

        prs = self.github.get_pull_requests(owner, repo, state="closed", per_page=30)
        if not isinstance(prs, list):
            prs = []
        merged = [p for p in prs if isinstance(p, dict) and p.get("merged_at")]
        recent_merged = [
            p for p in merged
            if self._parse_date(p["merged_at"]) > datetime.now(timezone.utc) - timedelta(days=30)
        ]
        acceptance_rate = len(merged) / len(prs) if prs else 0.0
        try:
            label_counts = self.github.get_label_counts(owner, repo)
        except Exception:
            label_counts = {}
        friendly_labels = sum(label_counts.values())

        has_guide = False
        try:
            has_guide = self.github.has_contributing_guide(owner, repo)
        except Exception:
            pass

        pushed = self._parse_date(repo_info.get("pushed_at")) if repo_info.get("pushed_at") else None
        days_since = (datetime.now(timezone.utc) - pushed).days if pushed else 9999

        # --- 各维度打分 ---
        # 1. PR 合并率 30%
        pr_score = min(30.0, acceptance_rate * 30.0)

        # 2. 友好标签数 25%
        label_score = min(25.0, float(friendly_labels) * 2.5)

        # 3. 贡献指南 15%
        guide_score = 15.0 if has_guide else 0.0

        # 4. 活跃度 15%（30天内更新满分）
        activity_score = max(0.0, 15.0 - days_since * 0.5)

        # 5. 社区规模 15%
        stars = repo_info.get("stargazers_count", 0) or 0
        forks = repo_info.get("forks_count", 0) or 0
        community_score = min(15.0, stars / 1000 * 7.5 + forks / 500 * 7.5)

        total = pr_score + label_score + guide_score + activity_score + community_score

        return ContributionFriendliness(
            total_score=total,
            pr_acceptance_rate=acceptance_rate,
            friendly_label_count=friendly_labels,
            has_contributing_guide=has_guide,
            days_since_update=days_since,
            recent_merged_prs=len(recent_merged),
            signals={
                "pr_score": round(pr_score, 1),
                "label_score": round(label_score, 1),
                "guide_score": guide_score,
                "activity_score": round(activity_score, 1),
                "community_score": round(community_score, 1),
                "label_counts": label_counts,
                "stars": stars,
                "forks": forks,
                "recent_prs": len(prs),
            },
        )

    @staticmethod
    def rank(repos_with_scores: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """按易蹭度评分降序排序。"""
        return sorted(
            repos_with_scores,
            key=lambda x: x.get("contribution_friendliness_score", 0),
            reverse=True,
        )

    @staticmethod
    def _parse_date(s: str) -> datetime:
        """解析 GitHub ISO 时间，兼容带/不带 Z。"""
        s = s.rstrip("Z").replace("Z", "")
        try:
            return datetime.fromisoformat(s).replace(tzinfo=timezone.utc)
        except Exception:
            # 兜底：旧代码用的 naive 解析
            return datetime.strptime(s, "%Y-%m-%dT%H:%M:%S").replace(tzinfo=timezone.utc)
