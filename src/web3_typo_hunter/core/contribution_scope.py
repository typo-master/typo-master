"""
Contribution Scope — 谁允许我们去提 PR。

2027-01-01 审计（``docs/audits/2027-01-01-product-value.md``）的结论是：往
**陌生大仓**提 1~2 行错词 PR 这条路径已被实证是骚扰 —— 46 条旧模板 PR 只合并 5
条（10.9%），40 条被关的里 36 条维护者一句话都没说，还有两条原话是
``does not add value … account activity farming`` 与 ``blocked user for a period``。

所以默认策略改成 **opt-in**：

- **自己的仓库**（owner 等于登录账号）→ 放行。这是用户自己的东西，怎么改都行。
- **别人的仓库** → 默认拒绝，必须在 ``data/contribution_optin.jsonl`` 里显式
  登记（带理由，可选有效期）才允许提交。
- 被用户级 ``repo_blocklist`` 屏蔽的仓库，即便 opt-in 也拒绝（屏蔽优先级最高）。

与 :mod:`pr_memory` 的分工：pr_memory 记「这个仓库之前接不接受我们」，这里是
「我们允不允许碰这个仓库」——判定顺序上后者更靠前，任何提交路径在写 GitHub
之前都要过它。
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

# 判定码：调用方与测试依赖这些稳定字符串，不用文案做判断。
OWN_REPO = "own_repo"
OPTED_IN = "opted_in"
NOT_OPTED_IN = "not_opted_in"
BLOCKED_BY_USER = "blocked_by_user"

OPTIN_PATH_ENV = "TYPOMASTER_CONTRIBUTION_OPTIN"
LOGIN_ENV = "TYPOMASTER_GITHUB_LOGIN"

# 一次进程内只解析一次登录名：闸门会被每个候选调用，不能每条都打一次 /user。
_LOGIN_CACHE: List[Optional[str]] = []


def project_root() -> Path:
    return Path(__file__).resolve().parents[3]


def optin_path() -> Path:
    """opt-in 名单，跟随 pr_history 账本目录以便测试隔离。"""
    import os

    override = os.getenv(OPTIN_PATH_ENV)
    if override:
        return Path(override)
    try:
        from . import pr_history

        ledger = getattr(pr_history, "LEDGER_PATH", None)
        if ledger is not None:
            return Path(ledger).parent / "contribution_optin.jsonl"
    except Exception:  # pragma: no cover
        pass
    return project_root() / "data" / "contribution_optin.jsonl"


def _now() -> datetime:
    return datetime.now(timezone.utc)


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


def _parse_time(value: Optional[str]) -> Optional[datetime]:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def _split(repo: str) -> Optional[tuple]:
    if not isinstance(repo, str) or "/" not in repo:
        return None
    owner, name = repo.split("/", 1)
    owner, name = owner.strip().lower(), name.strip().lower()
    if not owner or not name:
        return None
    return owner, name


def _target_key(value: str) -> Optional[str]:
    """把 ``owner/name`` 或 ``owner`` 归一成小写账本键；非法返回 None。"""
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip().lower().rstrip("/")
    if "/" in text:
        parts = _split(text)
        return "/".join(parts) if parts else None
    if text.startswith("@"):
        text = text[1:]
    return text or None


def add_optin(repo: str, reason: Optional[str] = None, days: Optional[int] = None) -> Dict[str, Any]:
    """显式允许往某个**别人的**仓库（或整个 owner）提交。返回写入的记录。

    ``repo`` 写成 ``owner/name`` 只放行该仓库；只写 ``owner`` 放行该账号下的全部
    仓库（与 ``repo_blocklist`` 的 owner 粒度对齐）。
    """
    target = _target_key(repo)
    if not target:
        raise ValueError(f"repo must look like owner/name or owner, got {repo!r}")
    expires_at = None
    if days is not None:
        expires_at = (_now() + timedelta(days=max(1, int(days))).replace(microsecond=0)).isoformat()
    row = {
        "repo": target,
        "reason": reason or "",
        "expires_at": expires_at,
        "created_at": _now().replace(microsecond=0).isoformat(),
    }
    path = optin_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(row, ensure_ascii=False) + "\n")
    return row


def remove_optin(repo: str) -> int:
    """撤销 opt-in，返回被移除的记录数（按行重写账本）。"""
    target = _target_key(repo)
    if not target:
        return 0
    path = optin_path()
    rows = _read_jsonl(path)
    kept = [r for r in rows if str(r.get("repo", "")).lower() != target]
    removed = len(rows) - len(kept)
    if removed:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in kept),
            encoding="utf-8",
        )
    return removed


def _has_optin(repo: str) -> bool:
    """仓库级或 owner 级 opt-in 任一命中即放行。"""
    parts = _split(repo)
    if not parts:
        return False
    owner, name = parts
    keys = {f"{owner}/{name}", owner}
    now = _now()
    for row in _read_jsonl(optin_path()):
        if str(row.get("repo", "")).lower() not in keys:
            continue
        expires = _parse_time(row.get("expires_at"))
        if expires is not None and expires <= now:
            continue
        return True
    return False


def allowed_external_repos() -> List[str]:
    """``config.yml`` 里 ``pr.allowed_external_repos`` 的显式白名单（小写 owner/name）。"""
    try:
        import yaml
        from pathlib import Path

        path = project_root() / "config.yml"
        if not path.is_file():
            return []
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        pr = data.get("pr") if isinstance(data, dict) else None
        if not isinstance(pr, dict):
            return []
        raw = pr.get("allowed_external_repos")
        if not isinstance(raw, list):
            return []
    except Exception:  # pragma: no cover - config read must never block
        return []
    repos = []
    for item in raw:
        parts = _split(str(item or ""))
        if parts:
            repos.append("/".join(parts))
    return repos


@dataclass
class ScopeDecision:
    """一次「能否对这个仓库动手」的判定。

    ``allowed`` 为真时 ``code`` 是放行理由（``own_repo`` / ``opted_in``）；
    为假时 ``code`` 是拒绝理由（``not_opted_in`` / ``blocked_by_user``），
    ``reason`` 是给人看的一句话。
    """

    allowed: bool
    code: str
    reason: str = ""
    repo: str = ""

    def as_dict(self) -> Dict[str, Any]:
        return {"allowed": self.allowed, "code": self.code, "reason": self.reason, "repo": self.repo}


def _login(client: Any = None) -> Optional[str]:
    """当前 GitHub 登录名；拿不到就返回 None（此时一律按「不是自己的仓」处理）。

    结果在进程内缓存，避免每个候选都打一次 ``/user``。显式 ``TYPOMASTER_GITHUB_LOGIN``
    可跳过网络调用（离线/测试用）。
    """
    import os

    explicit = os.getenv(LOGIN_ENV)
    if explicit and explicit.strip():
        return explicit.strip().lower()
    if _LOGIN_CACHE:
        return _LOGIN_CACHE[0]
    login = None
    try:
        if client is None:
            from .github_client import GitHubClient, resolve_github_token

            token = resolve_github_token()
            if token:
                client = GitHubClient(token=token)
        if client is not None:
            user = client.get_authenticated_user()
            if isinstance(user, dict):
                user = user.get("login")
            if isinstance(user, str) and user.strip():
                login = user.strip().lower()
    except Exception:  # pragma: no cover - 网络/凭据问题不应阻断判定以外的路径
        login = None
    _LOGIN_CACHE.append(login)
    return login


def reset_login_cache() -> None:
    """测试用：丢掉缓存的登录名。"""
    _LOGIN_CACHE.clear()


def check_contributable(
    repo: str,
    *,
    login: Optional[str] = None,
    client: Any = None,
) -> ScopeDecision:
    """判定是否允许往 ``repo`` 提 PR。

    ``login`` 可由调用方传入（避免每次判定都打一次 ``/user``）；否则用 ``client``
    或模块级 GitHub 凭据解析一次并缓存。拿不到登录名时**一律拒绝**——宁可不动，
    也不能在身份不明时往陌生仓提交。
    """
    parts = _split(repo)
    if not parts:
        return ScopeDecision(False, NOT_OPTED_IN, "仓库名不是 owner/name 形式", repo=repo)
    owner, _name = parts
    full = "/".join(parts)
    if login is None:
        login = _login(client)

    # 1. 用户级屏蔽优先级最高
    try:
        from . import repo_blocklist

        blocked = repo_blocklist.blocked_reason(full)
    except Exception:  # pragma: no cover
        blocked = None
    if blocked:
        return ScopeDecision(False, BLOCKED_BY_USER, blocked, repo=full)

    # 2. 自己的仓库直接放行
    if login and owner == login.strip().lower():
        return ScopeDecision(True, OWN_REPO, "", repo=full)
    if not login:
        # 身份不明时不放行任何仓库：宁可少提，也不能在不知道「我是谁」时往
        # 别人的仓库写东西。
        return ScopeDecision(
            False,
            NOT_OPTED_IN,
            "无法确认登录账号，不能判断是否为自己的仓库",
            repo=full,
        )

    # 3. 别人的仓库：显式 opt-in（仓库级或 owner 级）或 config 白名单才放行
    allowlist = {k for k in (_target_key(v) for v in allowed_external_repos()) if k}
    if _has_optin(full) or full in allowlist or owner in allowlist:
        return ScopeDecision(True, OPTED_IN, "", repo=full)
    return ScopeDecision(
        False,
        NOT_OPTED_IN,
        (
            f"{full} 不在允许列表中。往陌生仓库提交 1~2 行修复已被审计证明是骚扰"
            "（46 条模板 PR 仅合并 5 条，36 条被静默关闭）；确需提交请先 "
            f"`TYPOMASTER_CONTRIBUTION_OPTIN`/`add_optin` 显式登记该仓库。"
        ),
        repo=full,
    )


def describe(repo: str, *, login: Optional[str] = None, client: Any = None) -> Dict[str, Any]:
    """一次给出「能不能碰这个仓库」的判定**和**它的开关全景。

    对话/工作流入口需要能回答用户的两个问题：「我这个账号碰得了哪些仓」「为什么
    碰不了这个仓」。只回一个 allowed 布尔值，agent 只能写一次提交代码、撞上闸门
    才知道（审计 2027-01-01 的教训是选错仓比选错词更致命）。所以这里把判定、登录
    名解析状态、opt-in 名单、config 白名单、账本路径一次性交代清楚，并且**不抛
    异常**：名单读坏了就说读坏了，判定照旧 fail closed。
    """
    if login is None:
        try:
            login = _login(client)
        except Exception:  # pragma: no cover - describe 永不抛
            login = None
    # 跟判定同一口径（GitHub 登录名不区分大小写），别让调用方拿到 "CC11001100"
    # 又跟自己的 "cc11001100" 比不相等。
    login = login.strip().lower() if isinstance(login, str) and login.strip() else None
    try:
        decision = check_contributable(repo, login=login)
    except Exception as exc:  # pragma: no cover - 判定本身异常时如实说
        decision = ScopeDecision(False, NOT_OPTED_IN, f"无法判定：{exc}", repo=repo)
    try:
        optin_rows = _read_jsonl(optin_path())
    except Exception:  # pragma: no cover
        optin_rows = []
    try:
        allowlist = allowed_external_repos()
    except Exception:  # pragma: no cover
        allowlist = []
    return {
        "decision": decision.as_dict(),
        "login": (login or None),
        "optin": optin_rows,
        "config_allowlist": allowlist,
        "optin_path": str(optin_path()),
    }


__all__ = [
    "OWN_REPO",
    "OPTED_IN",
    "NOT_OPTED_IN",
    "BLOCKED_BY_USER",
    "OPTIN_PATH_ENV",
    "LOGIN_ENV",
    "ScopeDecision",
    "optin_path",
    "add_optin",
    "remove_optin",
    "allowed_external_repos",
    "check_contributable",
    "describe",
    "reset_login_cache",
]
