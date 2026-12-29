#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
core — 蹭 PR 能力的可复用代码底座

所有蹭 PR 能力（typo / 翻译 / issue 修复）共享这一层，避免重复封装：
  - GitHubClient:      GitHub API 客户端（fork、跨 fork PR、易蹭度信号探测）
  - RepoWorkspaceManager: 本地工作区生命周期（clone+fork / branch / commit / push-to-fork）
  - PRSubmitter:       PR 提交器（fork→push→跨 fork PR 的最后一公里）
  - RepoScorer:        易蹭度评分器（统一替代旧的 airdrop_potential 评分）
"""

from .github_client import GitHubClient, ForkResult
from .repo_workspace import RepoWorkspaceManager, Workspace
from .pr_submitter import PRSubmitter, PRSubmission
from .repo_scorer import RepoScorer, ContributionFriendliness
from .contribution_orchestrator import ContributionOrchestrator, TypoFixResult
from .goal_planner import GoalPlanner

__all__ = [
    "GitHubClient",
    "ForkResult",
    "RepoWorkspaceManager",
    "Workspace",
    "PRSubmitter",
    "PRSubmission",
    "RepoScorer",
    "ContributionFriendliness",
    "ContributionOrchestrator",
    "TypoFixResult",
    "GoalPlanner",
]
