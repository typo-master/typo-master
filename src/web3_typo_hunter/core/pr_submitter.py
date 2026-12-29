#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
core.pr_submitter — 可复用的 PR 提交底座

这是蹭 PR 的"最后一公里"：拿到一个已写好改动的 Workspace，提交并创建跨 fork PR。
所有蹭 PR 能力（typo / 翻译 / issue 修复）共享这一个提交器，统一处理：
  - commit 改动
  - push 到 fork
  - 创建跨 fork PR（head 自动带 fork owner 前缀）
  - 生成适配不同蹭点类型的 PR 标题/正文
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, List, Optional

from ..config.settings import PR_TEMPLATE
from ..utils.logger import logger
from .github_client import GitHubClient
from .repo_workspace import RepoWorkspaceManager, Workspace


@dataclass
class PRSubmission:
    """一次蹭 PR 提交的结果。"""

    success: bool
    pr_url: Optional[str] = None
    pr_number: Optional[int] = None
    branch_name: Optional[str] = None
    message: Optional[str] = None


class PRSubmitter:
    """统一的 PR 提交器，所有蹭点类型共用。"""

    def __init__(
        self,
        github_client: Optional[GitHubClient] = None,
        workspace_manager: Optional[RepoWorkspaceManager] = None,
    ):
        self.github = github_client or GitHubClient()
        self.workspace = workspace_manager or RepoWorkspaceManager(self.github)

    # ------------------------------------------------------------------ #
    # 通用提交入口
    # ------------------------------------------------------------------ #
    def submit(
        self,
        ws: Workspace,
        changed_files: List[str],
        title: str,
        body: str,
        commit_message: Optional[str] = None,
        cleanup: bool = True,
    ) -> PRSubmission:
        """
        提交改动并创建 PR。

        Args:
            ws: 已准备好的工作区
            changed_files: 改动的文件相对路径列表
            title: PR 标题
            body: PR 正文
            commit_message: 自定义提交信息，默认用 title
            cleanup: 是否在完成后清理本地工作区
        """
        if not changed_files:
            return PRSubmission(success=False, message="没有改动的文件")

        commit_msg = commit_message or title
        if not self.workspace.apply_changes(ws, changed_files, commit_msg):
            return PRSubmission(success=False, message="提交失败或无实际改动")

        if not self.workspace.push(ws):
            return PRSubmission(success=False, message="推送到 fork 失败", branch_name=ws.branch_name)

        result = self.github.create_pull_request(
            upstream_owner=ws.upstream_owner,
            repo=ws.repo,
            title=title,
            body=body,
            head_branch=ws.branch_name,
            fork_owner=ws.fork_owner,
        )

        if cleanup:
            self.workspace.cleanup(ws)

        if result.get("success"):
            logger.info(f"PR 创建成功: {result.get('html_url')}")
            return PRSubmission(
                success=True,
                pr_url=result.get("html_url"),
                pr_number=result.get("number"),
                branch_name=ws.branch_name,
            )

        return PRSubmission(
            success=False,
            message=result.get("message", "创建 PR 失败"),
            branch_name=ws.branch_name,
        )

    # ------------------------------------------------------------------ #
    # 适配不同蹭点类型的 PR 正文生成
    # ------------------------------------------------------------------ #
    @staticmethod
    def build_typo_pr_body(fixed_files: List[str], fixes_detail: str = "") -> str:
        """生成 typo 修复 PR 的正文。"""
        files_section = "\n".join(f"- `{f}`" for f in fixed_files)
        body = PR_TEMPLATE.format(fixed_files=files_section)
        if fixes_detail:
            body += "\n\n" + fixes_detail
        return body

    @staticmethod
    def build_translation_pr_body(target_lang: str, target_filename: str, source_filename: str) -> str:
        """生成翻译 PR 的正文。"""
        return f"""## Add {target_lang} translation

This PR adds a `{target_lang}` translation of `{source_filename}` as `{target_filename}`.

The translation preserves code blocks, links, and structure of the original document.
No source content is modified — only a new translation file is added.

If the project already has a translation workflow, I'm happy to adjust the file location or naming convention to match.
"""

    @staticmethod
    def build_issue_fix_pr_body(issue_number: Optional[int], issue_title: str, fix_summary: str) -> str:
        """生成 issue 修复 PR 的正文。"""
        ref = f"Closes #{issue_number}\n\n" if issue_number else ""
        return f"""## Fix: {issue_title}

{ref}{fix_summary}
"""
