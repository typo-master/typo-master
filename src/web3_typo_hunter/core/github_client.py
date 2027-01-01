#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
core.github_client — 可复用的 GitHub API 客户端底座

所有蹭 PR 能力（typo / 翻译 / issue）共享这一个客户端，避免重复封装。
关键能力：
  - fork 仓库（外部贡献提 PR 的前提）
  - 创建跨 fork PR（head 自动带 fork owner 前缀）
  - 读取仓库元信息、issues、PR 历史
  - 探测"易蹭度"信号：CONTRIBUTING.md、good-first-issue/help-wanted 标签
"""

from __future__ import annotations

import os
import time
from dataclasses import dataclass
from typing import Any, Dict, List, Optional

import requests

from ..config.settings import GITHUB_API_BASE_URL, GITHUB_API_HEADERS

# 本工具旧固定模板的特征，读风格样本时要跳过，否则会把旧模板学回来。
_LEGACY_PR_MARKERS = (
    "祝项目越来越好",
    "## 修复拼写错误",
    "修正文档中的拼写错误",
    "Generated with Claude",
    "generated-by footer",
)


def _read_gh_auth_token() -> str:
    """读取本机 ``gh auth token``。失败时返回空字符串，不记录输出。"""
    import subprocess

    try:
        proc = subprocess.run(
            ["gh", "auth", "token"],
            capture_output=True,
            text=True,
            timeout=10,
        )
    except (OSError, subprocess.TimeoutExpired):
        return ""
    if proc.returncode != 0:
        return ""
    return (proc.stdout or "").strip()


def resolve_github_token(explicit: Optional[str] = None) -> str:
    """按显式参数、``GITHUB_TOKEN``、``gh auth token`` 的顺序取 token。

    都没有时返回空字符串。调用方不得把返回值写入日志或仓库。
    """
    if isinstance(explicit, str) and explicit.strip():
        return explicit.strip()
    env = os.getenv("GITHUB_TOKEN")
    if isinstance(env, str) and env.strip():
        return env.strip()
    return _read_gh_auth_token()


@dataclass
class ForkResult:
    """fork 操作结果。"""

    success: bool
    fork_owner: Optional[str] = None  # fork 后归属的用户/组织
    fork_full_name: Optional[str] = None  # 形如 "myuser/repo"
    fork_clone_url: Optional[str] = None
    message: Optional[str] = None


class GitHubClient:
    """统一的 GitHub API 客户端，所有蹭 PR 能力共用。"""

    def __init__(self, token: Optional[str] = None):
        self.token = token
        self.headers = GITHUB_API_HEADERS.copy()
        if token:
            self.headers["Authorization"] = f"token {token}"

    # ------------------------------------------------------------------ #
    # 仓库元信息
    # ------------------------------------------------------------------ #
    def get_repository(self, owner: str, repo: str) -> Optional[Dict[str, Any]]:
        """获取仓库信息，失败返回 None。"""
        url = f"{GITHUB_API_BASE_URL}/repos/{owner}/{repo}"
        return self._make_request("GET", url)

    def search_repositories(
        self, query: str, sort: str = "updated", order: str = "desc", per_page: int = 30
    ) -> Dict[str, Any]:
        """Search repositories for the goal planner."""
        return self._make_request(
            "GET",
            f"{GITHUB_API_BASE_URL}/search/repositories",
            params={"q": query, "sort": sort, "order": order, "per_page": min(per_page, 100)},
        ) or {}

    def search_code(self, query: str, per_page: int = 10) -> Dict[str, Any]:
        """搜索代码。调用方要自己确认命中是独立单词，搜索结果只是候选。"""
        return self._make_request(
            "GET",
            f"{GITHUB_API_BASE_URL}/search/code",
            params={"q": query, "per_page": min(per_page, 100)},
            headers={"Accept": "application/vnd.github.text-match+json"},
        ) or {}

    def search_issues(
        self, query: str, sort: str = "updated", order: str = "desc", per_page: int = 30, page: int = 1
    ) -> Dict[str, Any]:
        """Search GitHub's global issue/PR index with an explicit query."""
        return self._make_request(
            "GET",
            f"{GITHUB_API_BASE_URL}/search/issues",
            params={"q": query, "sort": sort, "order": order, "per_page": min(per_page, 100), "page": page},
        ) or {}

    def get_authenticated_user(self) -> Optional[str]:
        """返回当前 token 对应的用户名，用于 fork 后定位 owner。"""
        url = f"{GITHUB_API_BASE_URL}/user"
        resp = self._make_request("GET", url)
        if isinstance(resp, dict) and resp.get("login"):
            return resp["login"]
        return None

    # ------------------------------------------------------------------ #
    # 文件内容（翻译蹭 PR 需要）
    # ------------------------------------------------------------------ #
    def get_readme(self, owner: str, repo: str) -> Optional[str]:
        """获取 README 文本内容（自动 base64 解码），失败返回 None。

        超过 1MB 的 README 走 contents API 时 GitHub 会返回空 content 和
        download_url；此时必须回退到 download_url，否则大仓库的 README 会被
        误判成“不存在”，进而把中文仓库当英文仓库。
        """
        url = f"{GITHUB_API_BASE_URL}/repos/{owner}/{repo}/readme"
        resp = self._make_request("GET", url)
        if not isinstance(resp, dict):
            return None
        content = resp.get("content")
        if content:
            import base64
            try:
                return base64.b64decode(content).decode("utf-8", errors="ignore")
            except Exception:
                return None
        download_url = resp.get("download_url")
        if download_url:
            raw = self._make_request("GET", download_url)
            if isinstance(raw, str):
                return raw
        return None

    def get_file(self, owner: str, repo: str, path: str) -> Optional[Dict[str, Any]]:
        """获取文件内容与 blob sha。更新文件时必须带回 sha。"""
        url = f"{GITHUB_API_BASE_URL}/repos/{owner}/{repo}/contents/{path}"
        resp = self._make_request("GET", url)
        if not isinstance(resp, dict) or not resp.get("content") or not resp.get("sha"):
            return None
        import base64
        try:
            text = base64.b64decode(resp["content"]).decode("utf-8")
        except Exception:
            return None
        return {"text": text, "sha": resp["sha"]}

    def put_file(
        self,
        owner: str,
        repo: str,
        path: str,
        content: str,
        message: str,
        sha: str,
        branch: str,
    ) -> Dict[str, Any]:
        """在指定分支更新一个已有文件。content 为原文，这里负责 base64。"""
        import base64
        url = f"{GITHUB_API_BASE_URL}/repos/{owner}/{repo}/contents/{path}"
        data = {
            "message": message,
            "content": base64.b64encode(content.encode("utf-8")).decode("ascii"),
            "sha": sha,
            "branch": branch,
        }
        resp = self._make_request("PUT", url, json=data)
        if isinstance(resp, dict) and resp.get("commit"):
            return {"success": True, "commit": resp["commit"].get("sha")}
        return {"success": False, "message": resp.get("message", "更新文件失败") if isinstance(resp, dict) else "更新文件失败"}

    def create_branch(self, owner: str, repo: str, branch: str, from_sha: str) -> bool:
        """从某个 commit 拉出新分支。"""
        url = f"{GITHUB_API_BASE_URL}/repos/{owner}/{repo}/git/refs"
        resp = self._make_request("POST", url, json={"ref": f"refs/heads/{branch}", "sha": from_sha})
        return isinstance(resp, dict) and bool(resp.get("ref"))

    def get_branch_sha(self, owner: str, repo: str, branch: str) -> Optional[str]:
        resp = self._make_request("GET", f"{GITHUB_API_BASE_URL}/repos/{owner}/{repo}/git/ref/heads/{branch}")
        if isinstance(resp, dict):
            return (resp.get("object") or {}).get("sha")
        return None

    def get_file_content(self, owner: str, repo: str, path: str) -> Optional[str]:
        """获取仓库内某文件的文本内容，失败返回 None。"""
        url = f"{GITHUB_API_BASE_URL}/repos/{owner}/{repo}/contents/{path}"
        resp = self._make_request("GET", url)
        if not isinstance(resp, dict) or not resp.get("content"):
            return None
        import base64
        try:
            return base64.b64decode(resp["content"]).decode("utf-8", errors="ignore")
        except Exception:
            return None

    # ------------------------------------------------------------------ #
    # Issues / PRs
    # ------------------------------------------------------------------ #
    def get_pull_requests(
        self,
        owner: str,
        repo: str,
        state: str = "closed",
        sort: str = "updated",
        direction: str = "desc",
        per_page: int = 30,
    ) -> Any:
        """获取 PR 列表。鉴权、权限、限流等错误体原样返回，不用空列表盖住。"""
        url = f"{GITHUB_API_BASE_URL}/repos/{owner}/{repo}/pulls"
        params = {
            "state": state,
            "sort": sort,
            "direction": direction,
            "per_page": per_page,
        }
        resp = self._make_request("GET", url, params=params)
        if isinstance(resp, list):
            return resp
        if isinstance(resp, dict):
            return resp
        return []

    def get_recent_merged_pull_requests(
        self, owner: str, repo: str, limit: int = 5
    ) -> List[Dict[str, str]]:
        """取最近合并的 PR 标题/正文，作为生成文案时的语气与版式参考。

        只保留真人提交且已合并的 PR：合并意味着维护者认可这种写法。
        网络/权限错误时返回空列表，风格推断失败不能阻断 PR 生成。
        """
        url = f"{GITHUB_API_BASE_URL}/repos/{owner}/{repo}/pulls"
        params = {
            "state": "closed",
            "sort": "updated",
            "direction": "desc",
            "per_page": max(limit * 3, 10),
        }
        resp = self._make_request("GET", url, params=params)
        if not isinstance(resp, list):
            return []
        samples: List[Dict[str, str]] = []
        for pr in resp:
            if not isinstance(pr, dict) or not pr.get("merged_at"):
                continue
            user = pr.get("user") or {}
            if str(user.get("type") or "").lower() == "bot":
                continue
            title = str(pr.get("title") or "").strip()
            body = str(pr.get("body") or "").strip()
            if not title:
                continue
            # 跳过本工具历史上用固定模板提交的 PR，避免把旧模板学回来。
            if any(marker in body for marker in _LEGACY_PR_MARKERS):
                continue
            samples.append({"title": title[:160], "body": body[:800]})
            if len(samples) >= limit:
                break
        return samples

    def get_own_pull_requests(
        self, owner: str, repo: str, *, per_page: int = 30
    ) -> Any:
        """返回本账号在该仓库创建的 PR（含状态），供记忆库回查是否被拒。

        GitHub 的 ``author`` 过滤需要用户名，先查当前登录账号；接口失败或
        非列表时原样返回错误体，绝不拿空列表掩盖鉴权/限流问题。
        """
        login = self.get_authenticated_user()
        if not login:
            return {"message": "unable to resolve authenticated user"}
        url = f"{GITHUB_API_BASE_URL}/repos/{owner}/{repo}/pulls"
        params = {
            "state": "all",
            "sort": "updated",
            "direction": "desc",
            "per_page": max(1, min(per_page, 100)),
        }
        resp = self._make_request("GET", url, params=params)
        if not isinstance(resp, list):
            return resp
        return [
            item for item in resp
            if isinstance(item, dict)
            and str((item.get("user") or {}).get("login") or "").lower() == login.lower()
        ]

    def get_pull_request_review_comments(
        self, owner: str, repo: str, number: int, per_page: int = 50
    ) -> Any:
        """获取一个 PR 的 issue/评审评论正文，用于学习维护者的拒绝理由。

        返回 ``[{"body": "...", "user": "..."}]``；非列表（鉴权/限流/404）原样
        返回错误体，绝不拿空列表掩盖。
        """
        url = f"{GITHUB_API_BASE_URL}/repos/{owner}/{repo}/issues/{number}/comments"
        resp = self._make_request("GET", url, params={"per_page": max(1, min(per_page, 100))})
        if not isinstance(resp, list):
            return resp
        comments: List[Dict[str, str]] = []
        for item in resp:
            if not isinstance(item, dict):
                continue
            body = str(item.get("body") or "").strip()
            if not body:
                continue
            comments.append({
                "body": body[:2000],
                "user": str((item.get("user") or {}).get("login") or ""),
            })
        return comments

    def get_pull_request_files(self, owner: str, repo: str, number: int) -> Any:
        """获取一个 PR 的文件名和 patch。错误体原样返回，不用空列表盖住。"""
        url = f"{GITHUB_API_BASE_URL}/repos/{owner}/{repo}/pulls/{number}/files"
        resp = self._make_request("GET", url, params={"per_page": 100})
        if isinstance(resp, list):
            return resp
        if isinstance(resp, dict):
            return resp
        return []

    def get_issues(
        self,
        owner: str,
        repo: str,
        state: str = "open",
        labels: Optional[str] = None,
        per_page: int = 50,
    ) -> List[Dict[str, Any]]:
        """获取 issue 列表（自动排除 PR）。"""
        url = f"{GITHUB_API_BASE_URL}/repos/{owner}/{repo}/issues"
        params: Dict[str, Any] = {"state": state, "per_page": per_page}
        if labels:
            params["labels"] = labels
        resp = self._make_request("GET", url, params=params)
        if not isinstance(resp, list):
            return []
        # GitHub issues 端点会返回 PR，需过滤
        return [i for i in resp if "pull_request" not in i]

    def get_issue(self, owner: str, repo: str, number: int) -> Optional[Dict[str, Any]]:
        """Fetch one issue, including its body and metadata."""
        return self._make_request("GET", f"{GITHUB_API_BASE_URL}/repos/{owner}/{repo}/issues/{number}")

    def get_pull_request(self, owner: str, repo: str, number: int) -> Optional[Dict[str, Any]]:
        """Fetch one pull request, including its description and status."""
        return self._make_request("GET", f"{GITHUB_API_BASE_URL}/repos/{owner}/{repo}/pulls/{number}")

    def get_pull_request_diff(self, owner: str, repo: str, number: int) -> str:
        """Fetch a PR diff without exposing credentials to callers."""
        url = f"{GITHUB_API_BASE_URL}/repos/{owner}/{repo}/pulls/{number}"
        response = self._make_request("GET", url, headers={"Accept": "application/vnd.github.v3.diff"})
        return response if isinstance(response, str) else ""

    # ------------------------------------------------------------------ #
    # Fork（外部贡献提 PR 的关键前提）
    # ------------------------------------------------------------------ #
    def create_fork(self, owner: str, repo: str) -> ForkResult:
        """
        Fork 上游仓库到当前 token 用户名下。

        Fork 操作是异步的：GitHub 立即返回 202，但 fork 仓库可能还需几秒才可用。
        本方法会轮询等待 fork 仓库出现。
        """
        url = f"{GITHUB_API_BASE_URL}/repos/{owner}/{repo}/forks"
        resp = self._make_request("POST", url)

        if isinstance(resp, dict) and resp.get("full_name"):
            fork_owner = resp["owner"]["login"]
            fork_full_name = resp["full_name"]
            fork_clone_url = resp.get("clone_url")
            # 等待 fork 真正可用
            if not self._wait_for_fork_ready(fork_owner, repo):
                return ForkResult(
                    success=False,
                    fork_owner=fork_owner,
                    fork_full_name=fork_full_name,
                    message="fork 已创建但仓库未在预期时间内就绪",
                )
            return ForkResult(
                success=True,
                fork_owner=fork_owner,
                fork_full_name=fork_full_name,
                fork_clone_url=fork_clone_url,
            )

        msg = resp.get("message", "未知错误") if isinstance(resp, dict) else "未知错误"
        return ForkResult(success=False, message=msg)

    def _wait_for_fork_ready(
        self, fork_owner: str, repo: str, max_wait: int = 30, interval: int = 2
    ) -> bool:
        """轮询直到 fork 仓库可被克隆。"""
        deadline = time.time() + max_wait
        while time.time() < deadline:
            info = self.get_repository(fork_owner, repo)
            if info and not (isinstance(info, dict) and info.get("message")):
                return True
            time.sleep(interval)
        return False

    # ------------------------------------------------------------------ #
    # 创建跨 fork PR
    # ------------------------------------------------------------------ #
    def create_pull_request(
        self,
        upstream_owner: str,
        repo: str,
        title: str,
        body: str,
        head_branch: str,
        fork_owner: Optional[str] = None,
        base: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        创建 PR。当从 fork 提 PR 时，head 必须形如 "fork_owner:branch"，
        否则 GitHub 无法定位来源分支——这是旧实现的核心 bug。
        """
        # 自动探测默认分支作为 base
        if not base:
            base = self._get_default_branch(upstream_owner, repo)

        head = f"{fork_owner}:{head_branch}" if fork_owner else head_branch

        url = f"{GITHUB_API_BASE_URL}/repos/{upstream_owner}/{repo}/pulls"
        data = {"title": title, "body": body, "head": head, "base": base}
        result = self._make_request("POST", url, json=data)

        if isinstance(result, dict) and result.get("html_url"):
            return {"success": True, **result}

        # base 不存在时回退 master
        msg = result.get("message", "") if isinstance(result, dict) else ""
        if "base" in msg.lower() and base != "master":
            data["base"] = "master"
            data["head"] = head
            result = self._make_request("POST", url, json=data)
            if isinstance(result, dict) and result.get("html_url"):
                return {"success": True, **result}

        return {
            "success": False,
            "message": msg or "创建 PR 失败",
            "response": result,
        }

    def create_issue(
        self,
        owner: str,
        repo: str,
        title: str,
        body: str = "",
        labels: Optional[List[str]] = None,
    ) -> Dict[str, Any]:
        """在本仓创建一个 issue，返回 ``success`` / ``message`` 与原始响应。

        与 ``create_pull_request`` 保持同一套返回语义：成功时带 ``html_url`` /
        ``number``，失败时 ``message`` 直接来自 GitHub（不吞、不改写），调用方
        可以原样展示给用户作为可读失败原因。
        """
        url = f"{GITHUB_API_BASE_URL}/repos/{owner}/{repo}/issues"
        data: Dict[str, Any] = {"title": title, "body": body}
        if labels:
            data["labels"] = list(labels)
        result = self._make_request("POST", url, json=data)

        if isinstance(result, dict) and result.get("html_url"):
            return {"success": True, **result}

        msg = result.get("message", "") if isinstance(result, dict) else ""
        status = result.get("status_code") if isinstance(result, dict) else None
        if not msg:
            msg = "创建 issue 失败"
        if status:
            msg = f"{msg} (HTTP {status})"
        return {"success": False, "message": msg, "response": result}

    def _get_default_branch(self, owner: str, repo: str) -> str:
        info = self.get_repository(owner, repo)
        if isinstance(info, dict) and info.get("default_branch"):
            return info["default_branch"]
        return "main"

    # ------------------------------------------------------------------ #
    # 易蹭度信号探测
    # ------------------------------------------------------------------ #
    def has_contributing_guide(self, owner: str, repo: str) -> bool:
        """是否存在 CONTRIBUTING.md（贡献友好度信号）。"""
        for path in ("CONTRIBUTING.md", "CONTRIBUTING.rst", ".github/CONTRIBUTING.md", "docs/CONTRIBUTING.md"):
            url = f"{GITHUB_API_BASE_URL}/repos/{owner}/{repo}/contents/{path}"
            resp = self._make_request("GET", url)
            if isinstance(resp, dict) and resp.get("name"):
                return True
        return False

    def get_contributing_guide(self, owner: str, repo: str) -> Optional[Dict[str, str]]:
        """获取仓库的 CONTRIBUTING 文本，用于判断 PR 语言要求。"""
        for path in (
            "CONTRIBUTING.md",
            ".github/CONTRIBUTING.md",
            "docs/CONTRIBUTING.md",
            "CONTRIBUTING.rst",
            "CONTRIBUTING",
        ):
            text = self.get_file_content(owner, repo, path)
            if isinstance(text, str) and text.strip():
                return {"path": path, "text": text}
        return None

    def get_pull_request_template(self, owner: str, repo: str) -> Optional[Dict[str, str]]:
        """获取 PR 模板文本，生成正文时尽量沿用其结构。"""
        for path in (
            ".github/PULL_REQUEST_TEMPLATE.md",
            ".github/pull_request_template.md",
            "PULL_REQUEST_TEMPLATE.md",
            "docs/PULL_REQUEST_TEMPLATE.md",
        ):
            text = self.get_file_content(owner, repo, path)
            if isinstance(text, str) and text.strip():
                return {"path": path, "text": text}
        return None

    def get_label_counts(self, owner: str, repo: str) -> Dict[str, int]:
        """统计 good-first-issue / help-wanted 等友好标签的 open issue 数。"""
        friendly = ("good first issue", "help wanted", "beginner friendly", "up for grabs", "easy")
        counts: Dict[str, int] = {}
        for label in friendly:
            issues = self.get_issues(owner, repo, state="open", labels=label, per_page=100)
            counts[label] = len(issues)
        return counts

    # ------------------------------------------------------------------ #
    # 底层请求
    # ------------------------------------------------------------------ #
    def _make_request(
        self,
        method: str,
        url: str,
        params: Optional[Dict] = None,
        json: Optional[Dict] = None,
        headers: Optional[Dict[str, str]] = None,
        retry_count: int = 3,
    ) -> Any:
        request_headers = self.headers.copy()
        if headers:
            request_headers.update(headers)
        saw_rate_limit = False
        for attempt in range(retry_count):
            try:
                response = requests.request(
                    method=method,
                    url=url,
                    headers=request_headers,
                    params=params,
                    json=json,
                    timeout=30,
                )

                limited = response.status_code in (403, 429) and (
                    "rate limit" in response.text.lower() or response.headers.get("Retry-After")
                )
                if limited:
                    saw_rate_limit = True
                    retry_after = response.headers.get("Retry-After")
                    reset_time = int(response.headers.get("X-RateLimit-Reset", 0))
                    wait_time = (
                        int(retry_after)
                        if retry_after and retry_after.isdigit()
                        else max(reset_time - int(time.time()), 0) + 1
                        if reset_time
                        else 60 * (attempt + 1)
                    )
                    time.sleep(min(max(wait_time, 1), 60))
                    continue

                if 200 <= response.status_code < 300:
                    content_type = response.headers.get("Content-Type", "").lower()
                    if "json" in content_type:
                        return response.json() if response.text else {}
                    return response.text

                # 404 等不必重试
                if 400 <= response.status_code < 500 and response.status_code != 429:
                    return {"message": response.text, "status_code": response.status_code}

                if attempt < retry_count - 1:
                    time.sleep(2 * (attempt + 1))

            except Exception:
                if attempt < retry_count - 1:
                    time.sleep(2 * (attempt + 1))

        if saw_rate_limit:
            return {"message": "rate limit exceeded", "status_code": 429}
        return {"message": "请求失败，已达到最大重试次数"}
