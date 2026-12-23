#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
core.repo_workspace — 可复用的本地仓库工作区底座

所有蹭 PR 能力（typo / 翻译 / issue）共享这一个工作区，统一管理：
  clone（自动 fork 外部仓库）→ 切分支 → 写文件 → commit → push 到 fork

旧 RepoManager 的致命问题：直接 push 回上游 origin，对外部仓库必然失败。
本底座改为：对外部仓库先 fork，push 到 fork 的 remote，再由 PRSubmitter 建跨 fork PR。
"""

from __future__ import annotations

import os
import shutil
import subprocess
import time
from dataclasses import dataclass
from typing import Any, Dict, List, Optional

from git import GitCommandError, Repo

from ..config.settings import REPOS_DIR
from ..utils.logger import logger
from .github_client import ForkResult, GitHubClient

# One source of truth for the git options that stop an untrusted repository
# from making git itself run a program (hooks, fsmonitor, sshCommand, askPass,
# credential helper). Used by every sandboxed git invocation in this package.
try:  # the sandbox package is optional in local dev
    from agent_sandbox.sandbox import GIT_NO_REPO_PROGRAMS  # noqa: F401
except Exception:  # pragma: no cover - vendored fallback
    GIT_NO_REPO_PROGRAMS = (
        "-c", "core.hooksPath=/dev/null",
        "-c", "core.fsmonitor=false",
        "-c", "core.sshCommand=false",
        "-c", "core.askPass=",
        "-c", "core.pager=cat",
        "-c", "credential.helper=",
        "-c", "filter.split.clean=",
        "-c", "filter.split.smudge=",
        "-c", "filter.lfs.clean=",
        "-c", "filter.lfs.smudge=",
        "-c", "protocol.allow=never",
        "-c", "protocol.file.allow=never",
    )

# Clone runs against *untrusted* repositories: a crafted repo can carry hooks,
# LFS filters or a submodule that executes on checkout, and `git` would run it
# as the backend process (root on the server). The sandbox is off by default in
# local dev (bubblewrap is optional there) but must be on in production.
_SANDBOX_ON_UNAVAILABLE = os.getenv("TYPOMASTER_SANDBOX_MODE", "error").strip().lower()
if _SANDBOX_ON_UNAVAILABLE not in {"error", "warn"}:
    _SANDBOX_ON_UNAVAILABLE = "error"
_CLONE_SANDBOXES_NETWORK = os.getenv("TYPOMASTER_SANDBOX_NETWORK", "1").strip() not in {"0", "false", "no"}


_ISOLATION_AVAILABLE: Optional[bool] = None


def _clone_isolation_available() -> bool:
    """Whether control-plane clones can get their own network namespace.

    ``network_isolation`` is fail-closed in the sandbox: asking for it on a host
    that cannot build one (Ubuntu 24.04's AppArmor blocks unprivileged user
    namespaces, which slirp4netns needs) makes every clone fail. So the clone
    asks for it only when this host can honour it, and says so once otherwise —
    the residual exposure is that a clone's network shares the control plane's
    namespace, where only `git` runs with hooks disabled.
    """
    global _ISOLATION_AVAILABLE
    if _ISOLATION_AVAILABLE is None:
        try:
            from src.agent_framework.sandbox import network_isolation_tools

            usable, reason = network_isolation_tools()
        except Exception as exc:  # noqa: BLE001 - an old sandbox has no check
            usable, reason = False, f"network_isolation_tools unavailable: {exc}"
        _ISOLATION_AVAILABLE = bool(usable)
        if not usable:
            logger.warning(
                "sandboxed clone runs without a private network namespace: %s. "
                "Only git runs there (hooks/filters disabled); project code runs "
                "on the worker, which enforces isolation.", reason)
    return _ISOLATION_AVAILABLE


@dataclass
class Workspace:
    """一次蹭 PR 工作的本地工作区句柄。"""

    local_path: str
    upstream_owner: str
    repo: str
    branch_name: str
    # fork 信息：若蹭的是别人的仓库，push 目标是 fork；若是自己的仓库，则为 None
    fork_owner: Optional[str] = None
    fork_full_name: Optional[str] = None


class RepoWorkspaceManager:
    """统一的工作区管理器，所有蹭 PR 流程共用。"""

    def __init__(self, github_client: Optional[GitHubClient] = None, base_path: str = REPOS_DIR):
        self.github = github_client or GitHubClient()
        self.base_path = base_path
        os.makedirs(base_path, exist_ok=True)

    # ------------------------------------------------------------------ #
    # 准备工作区：clone + 必要时 fork + 切分支
    # ------------------------------------------------------------------ #
    def prepare(
        self,
        owner: str,
        repo: str,
        branch_name: Optional[str] = None,
        force_fork: bool = False,
    ) -> Workspace:
        """
        准备一个可写工作区。

        Args:
            owner: 上游仓库 owner
            repo: 仓库名
            branch_name: 工作分支名，默认按时间戳生成
            force_fork: 强制 fork（即使对自有仓库也 fork）

        Returns:
            Workspace 句柄，后续可写文件 / commit / push。
        """
        if not branch_name:
            branch_name = f"contribute-{int(time.time())}"

        repo_info = self.github.get_repository(owner, repo)
        if not repo_info or (isinstance(repo_info, dict) and repo_info.get("message")):
            raise RuntimeError(f"无法获取仓库 {owner}/{repo}：{repo_info}")

        fork_owner: Optional[str] = None
        fork_full_name: Optional[str] = None
        # 先只读克隆上游。fork 推迟到真正 push 时，扫描/干跑不会在 GitHub 留下 fork。
        clone_url = repo_info["clone_url"]
        needs_fork = force_fork or not self._can_push_to_upstream(repo_info)

        local_path = os.path.join(self.base_path, f"{owner}__{repo}")
        self._clone_or_update(clone_url, local_path)

        if needs_fork:
            logger.info(f"{owner}/{repo} 需要外部贡献，fork 将在推送时创建")
            fork_owner = ""  # 非 None 表示推送前必须 fork；真正的 owner 由 ensure_fork 填上
            self._configure_upstream_remote(local_path, clone_url, owner, repo)

        branch = self._create_branch(local_path, branch_name)
        logger.info(f"工作区就绪: {local_path} @ {branch}")

        return Workspace(
            local_path=local_path,
            upstream_owner=owner,
            repo=repo,
            branch_name=branch,
            fork_owner=fork_owner,
            fork_full_name=fork_full_name,
        )

    # ------------------------------------------------------------------ #
    # 写文件、提交、推送
    # ------------------------------------------------------------------ #
    def write_file(self, ws: Workspace, rel_path: str, content: str) -> None:
        """向工作区写文件（自动创建父目录）。"""
        abs_path = os.path.join(ws.local_path, rel_path)
        os.makedirs(os.path.dirname(abs_path), exist_ok=True)
        with open(abs_path, "w", encoding="utf-8") as f:
            f.write(content)
        logger.info(f"写入文件: {rel_path}")

    def apply_changes(
        self,
        ws: Workspace,
        changed_files: List[str],
        commit_message: str,
    ) -> bool:
        """提交指定文件列表。"""
        if not changed_files:
            logger.warning("没有需要提交的更改")
            return False
        # `git add` / `commit` on an untrusted work tree execute repo hooks
        # (pre-commit, filters) as the host process; go through the sandbox.
        self._run_git_in_repo(["add", "--", *changed_files], ws.local_path)
        status = self._run_git_in_repo(
            ["status", "--porcelain"], ws.local_path
        )
        if not (status.stdout or "").strip():
            logger.warning("工作区无脏改动，跳过提交")
            return False
        self._run_git_in_repo(
            ["-c", "user.name=typomaster", "-c", "user.email=typomaster@localhost",
             "commit", "-m", commit_message],
            ws.local_path,
        )
        logger.info(f"已提交: {commit_message}")
        return True

    def push(self, ws: Workspace) -> bool:
        """推送当前分支到 fork（或自有 origin）。外部仓库在这里才真正 fork。"""
        if ws.fork_owner is not None and not ws.fork_full_name:
            if not self.ensure_fork(ws):
                return False
        try:
            # Push executes the repo's pre-push hook; keep it inside the sandbox
            # (and hooks are disabled on the command line there).
            self._run_git_in_repo(
                ["push", "origin", f"{ws.branch_name}:{ws.branch_name}"],
                ws.local_path,
                network=True,
            )
            logger.info(f"已推送分支 {ws.branch_name}")
            return True
        except Exception as e:
            logger.error(f"推送失败: {self._redact(str(e))}")
            return False

    def ensure_fork(self, ws: Workspace) -> bool:
        """为外部仓库创建 fork，并把带 token 的地址设为 origin。"""
        fork: ForkResult = self.github.create_fork(ws.upstream_owner, ws.repo)
        if not fork.success:
            logger.error(f"fork {ws.upstream_owner}/{ws.repo} 失败：{fork.message}")
            return False
        ws.fork_owner = fork.fork_owner
        ws.fork_full_name = fork.fork_full_name
        clone_url = fork.fork_clone_url or f"https://github.com/{fork.fork_owner}/{ws.repo}.git"
        authed = self._authenticated_url(clone_url)
        repo = Repo(ws.local_path)
        try:
            repo.delete_remote("origin")
        except Exception:
            pass
        repo.create_remote("origin", authed or clone_url)
        logger.info(f"fork 就绪: {ws.fork_full_name}")
        return True

    @staticmethod
    def _redact(text: str) -> str:
        """日志里不能出现 x-access-token。"""
        import re
        return re.sub(r"x-access-token:[^@\s]+@", "x-access-token:***@", text)

    def _authenticated_url(self, clone_url: str) -> Optional[str]:
        """给 https clone 地址注入 token。token 不写入日志。"""
        token = getattr(self.github, "token", None)
        if not token or not clone_url.startswith("https://github.com/"):
            return None
        return clone_url.replace("https://github.com/", f"https://x-access-token:{token}@github.com/", 1)

    # ------------------------------------------------------------------ #
    # 清理
    # ------------------------------------------------------------------ #
    def cleanup(self, ws: Workspace) -> bool:
        if os.path.exists(ws.local_path):
            shutil.rmtree(ws.local_path, ignore_errors=True)
            return True
        return False

    # ------------------------------------------------------------------ #
    # 内部辅助
    # ------------------------------------------------------------------ #
    def _can_push_to_upstream(self, repo_info: Dict[str, Any]) -> bool:
        """判断当前 token 是否对上游仓库有 push 权限。"""
        perms = repo_info.get("permissions") or {}
        return bool(perms.get("push"))

    def _clone_or_update(self, clone_url: str, local_path: str) -> None:
        if os.path.exists(local_path):
            try:
                # A reuse path runs `git pull` against an already-untrusted
                # clone (that very repo's hooks/filters are in the work tree),
                # so it, too, must go through the sandbox with hooks disabled.
                self._run_git_in_repo(["checkout", "HEAD"], local_path)
                for ref in ("main", "master"):
                    try:
                        self._run_git_in_repo(["checkout", ref], local_path)
                        break
                    except Exception:
                        continue
                self._run_git_in_repo(["pull", "--ff-only"], local_path, network=True)
                logger.info(f"已更新本地仓库: {local_path}")
                return
            except Exception:
                shutil.rmtree(local_path, ignore_errors=True)
        logger.info(f"克隆仓库: {self._redact(clone_url)} -> {local_path}")
        # 本机 https 会被 url.insteadOf 改写成 ssh 后挂起，走 gh 已登录的 git 通道做浅克隆。
        owner_repo = self._owner_repo_from_url(clone_url)
        if not owner_repo:
            # Non-GitHub URL (another remote, or — as in tests — a local path).
            # The sandbox deliberately allows only the https transport, so a
            # local `file://` clone must bypass it rather than be mislabelled
            # as a sandbox failure.
            Repo.clone_from(clone_url, local_path, depth=1)
            return
        if self._gh_available():
            self._sandboxed_clone(
                ["gh", "repo", "clone", owner_repo, local_path, "--", "--depth", "1"],
                local_path,
            )
            return
        self._sandboxed_clone(
            [
                "git",
                # Hooks, fsmonitor, askPass, credential helpers: programs the
                # repository's config could otherwise make git run.
                *GIT_NO_REPO_PROGRAMS,
                # Only https; file/ssh transports are refused so a repository
                # URL cannot reach arbitrary local paths or spawn ssh.
                "-c", "protocol.https.allow=always",
                "clone", "--depth", "1", clone_url, local_path,
            ],
            local_path,
        )

    def _run_git_in_repo(
        self, args: List[str], local_path: str, *, network: bool = False
    ) -> "subprocess.CompletedProcess[str]":
        """Run read/commit/push git commands on a repo **inside the sandbox**.

        Unlike the clone, this directory already contains attacker-authored
        files and a ``.git`` directory: repo hooks and smudge/clean filters
        would run on the host process if invoked directly. They are disabled
        on the command line, the destination is the only writable path, and
        network is off unless the command needs GitHub.

        The work tree is left untouched (``scrub_write_dir`` stays off) — it
        is the job's own content, not a receive area.
        """
        from src.agent_framework.sandbox import SandboxPolicy, run

        policy = SandboxPolicy(
            read_roots=[local_path],
            write_dir=local_path,
            network=network,
            # Same rule as the clone (see _clone_isolation_available): isolate
            # networked git when the host supports it.
            network_isolation=_clone_isolation_available(),
            timeout=180,
            env={
                "PATH": "/usr/bin:/bin",
                "HOME": "/tmp",
                "GIT_TERMINAL_PROMPT": "0",
                "GIT_CONFIG_GLOBAL": "/dev/null",
                "GIT_CONFIG_SYSTEM": "/dev/null",
            },
        )
        # Shared hardening list: hooks, fsmonitor (a *command* the repo's
        # .git/config can set), sshCommand, askPass and credential helpers
        # would otherwise be executed by git itself on this untrusted tree.
        argv = [
            "git",
            *GIT_NO_REPO_PROGRAMS,
            "-c", "protocol.https.allow=always",
            # Production pushes over https only. file:// would let a crafted
            # remote URL read/write arbitrary local repos; it stays off.
            *args,
        ]
        result = run(
            argv, policy, cwd=local_path, on_unavailable=_SANDBOX_ON_UNAVAILABLE
        )
        if not result.ok:
            raise RuntimeError(
                f"git {args and args[0]} (`{self._redact(' '.join(argv))}`) failed "
                f"(exit {result.returncode}): {result.stderr[-400:]}"
            )
        return result

    @staticmethod
    def _gh_available() -> bool:
        """Whether ``gh`` is installed *and* logged in on this host."""
        import shutil

        if shutil.which("gh") is None:
            return False
        return os.path.isfile(os.path.expanduser("~/.config/gh/hosts.yml"))

    def _sandboxed_clone(self, argv: List[str], local_path: str) -> None:
        """Run the clone inside the process sandbox.

        The destination is the only writable path; network is on because the
        clone must reach GitHub, but host files, credentials and the rest of
        the filesystem are invisible. ``git`` hooks and protocol helpers are
        disabled on the command line so a cloned repo cannot run code.

        When the caller authenticated through ``gh`` (dev), only that CLI's
        config directory is bound read-only so the clone keeps working —
        nothing else from the user's home is exposed.
        """
        from src.agent_framework.sandbox import SandboxPolicy, run

        # The clone destination is the writable area; when the caller keeps
        # each repo under a root, that root is the parent. Only this one
        # directory is exposed for writing, nothing else from the host.
        destination = os.path.abspath(local_path)
        write_dir = destination
        read_roots = [destination]
        env = {"GIT_TERMINAL_PROMPT": "0"}
        gh_config = os.path.expanduser("~/.config/gh")
        if argv[0] == "gh" and os.path.isfile(os.path.join(gh_config, "hosts.yml")):
            # The CLI reads its credentials from a config dir that must be
            # visible; bind only that directory and point HOME at it so no
            # other user data (ssh keys, gitconfig, browsers) is exposed.
            read_roots.append(gh_config)
            env.update(
                {"HOME": gh_config, "XDG_CONFIG_HOME": gh_config, "GH_CONFIG_DIR": gh_config}
            )
        policy = SandboxPolicy(
            read_roots=read_roots,
            write_dir=write_dir,
            network=_CLONE_SANDBOXES_NETWORK,
            # Isolate when this host can. On Ubuntu 24.04 AppArmor forbids the
            # unprivileged user namespace slirp4netns needs, so isolation is
            # unavailable there; the clone then runs in the host's network
            # namespace and the reason is logged once (see _isolation_note).
            # What runs here is `git` itself with hooks/filters disabled, not
            # arbitrary project code — the latter executes on the worker, where
            # isolation is enforced and fail-closed.
            network_isolation=_clone_isolation_available(),
            timeout=300,
            env=env,
            # Destination is meant to be empty (the clone fills it). This
            # drops anything pre-planted in it before the clone runs.
            scrub_write_dir=True,
        )
        result = run(
            argv,
            policy,
            cwd=write_dir,
            on_unavailable=_SANDBOX_ON_UNAVAILABLE,
        )
        if not result.ok:
            raise RuntimeError(
                f"sandboxed clone failed (exit {result.returncode}): {result.stderr[-400:]}"
            )

    @staticmethod
    def _owner_repo_from_url(clone_url: str) -> Optional[str]:
        """从 GitHub clone 地址抽出 owner/repo。非 GitHub 地址返回 None。"""
        import re
        match = re.search(r"github\.com[:/]([^/]+)/([^/]+?)(?:\.git)?$", clone_url)
        if not match:
            return None
        return f"{match.group(1)}/{match.group(2)}"

    def _configure_upstream_remote(
        self, local_path: str, upstream_url: str, upstream_owner: str, repo: str
    ) -> None:
        """只读克隆后，把上游留在 upstream，origin 等真正 fork 时再设。"""
        r = Repo(local_path)
        try:
            origin = r.remote("origin")
            if "upstream" not in [remote.name for remote in r.remotes]:
                origin.rename("upstream")
        except (ValueError, GitCommandError):
            pass

    def _configure_fork_remote(
        self, local_path: str, fork_clone_url: str, upstream_owner: str, repo: str
    ) -> None:
        """把 fork 设为 origin（push 目标），上游设为 upstream（拉最新代码）。"""
        r = Repo(local_path)
        # origin 现在指向上游，重命名为 upstream
        try:
            origin = r.remote("origin")
            origin.rename("upstream")
        except (ValueError, GitCommandError):
            pass
        # fork 设为 origin
        try:
            r.delete_remote(r.remote("origin"))  # 若上面 rename 没成功
        except Exception:
            pass
        try:
            r.create_remote("origin", fork_clone_url)
        except Exception:
            pass  # 已存在
        # Fetch/checkout/merge execute the repository's post-checkout hook and
        # fsmonitor, so they run inside the sandbox (hooks disabled there).
        try:
            self._run_git_in_repo(["fetch", "upstream"], local_path, network=True)
            self._run_git_in_repo(["checkout", "main"], local_path)
            self._run_git_in_repo(["merge", "upstream/main"], local_path)
        except Exception as e:
            logger.warning(f"同步上游到 fork 时出错（可继续）: {e}")

    def _create_branch(self, local_path: str, branch_name: str) -> str:
        """Create/checkout the work branch **inside the sandbox**.

        ``git checkout`` runs the repository's ``post-checkout`` hook, its
        fsmonitor and smudge/clean filters — all attacker-authored in a cloned
        tree. Done directly here it was host-side code execution as the backend
        user; every step below goes through the sandbox with hooks disabled.
        """
        for ref in ("main", "master"):
            try:
                self._run_git_in_repo(["checkout", ref], local_path)
                break
            except Exception:
                continue
        self._run_git_in_repo(["checkout", "-B", branch_name], local_path)
        return branch_name
