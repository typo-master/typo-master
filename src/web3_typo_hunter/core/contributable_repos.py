"""
Contributable Repos — 「这个账号到底能往哪些仓写」。

2027-01-01 的收窄（见 :mod:`contribution_scope`）解决了骚扰问题，但诊断
2027-01-02 的真实干跑暴露了它的另一半副作用：4 个候选**全部**卡在
``foreign_repo``。原因是当时的「能碰哪些仓」只有一条判据 —— owner 名等于
登录名。而在真实账号上这条判据把绝大多数可写仓都排除掉了：

- ``owner`` 251 个、``collaborator`` 367 个、``organization_member`` 3360 个；
  其中 ``permissions.push == true`` 的非归档非 fork 仓库共 3578 个，
  owner 名匹配只覆盖其中 251 个（7%）。
- 换句话说，agent 一边在**自己的** 3578 个可写仓里找不到该改的地方，
  一边跑去**陌生**大仓提 1 行错词 —— 正是审计里合并率 10.9% 的那条路。

所以这里把「授权范围」的定义换成 GitHub 的真实授权事实：**push 权限**。

判定优先级（从高到低）：

1. ``repo_blocklist`` 用户级屏蔽 —— 即便可写也不碰（意图最高）。
2. 已知可写清单命中（:func:`list_writable_repos`，``/user/repos`` 按
   ``sort=pushed`` 翻页选 ``permissions.push`` 的仓）→ 立即放行。清单只用来
   **快速放行**：分页会漂移、可能漏仓（实测漏过 ``cc11001100/typo-master``），
   所以漏掉的仓不会被判死，而是落到第 3 步。
3. 单仓 ``/repos/{owner}/{repo}`` **精确复核**（:func:`repo_push_permission`）
   —— 判定「这一个仓」时只有它算数。
4. 确认没有 push 权限 → 拒绝，理由码 ``not_writable``。
5. 清单与精确查询都拿不到 → 退回 :mod:`contribution_scope` 的 opt-in 判据，
   并如实报告 ``writable_known=False``（不确定，而不是「不可写」）。
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Set

# 判定码：调用方与测试依赖这些稳定字符串，不要用文案做判断。
WRITABLE = "writable"
NOT_WRITABLE = "not_writable"
OPTED_IN = "opted_in"  # 兼容旧码，仍由 contribution_scope 返回
BLOCKED_BY_USER = "blocked_by_user"

#: 一次进程内最多为一个仓打几次 ``/repos``；调用方只在需要时查。
_MAX_LOOKUPS = 24
#: ``/user/repos`` 最多翻几页（100/页）。40 页 = 4000，覆盖当前 3578 且有富余。
MAX_PAGES = 40


def project_root() -> Path:
    return Path(__file__).resolve().parents[3]


def _split(repo: str) -> Optional[tuple]:
    if not isinstance(repo, str) or "/" not in repo:
        return None
    owner, name = repo.split("/", 1)
    owner, name = owner.strip().lower(), name.strip().lower()
    if not owner or not name:
        return None
    return owner, name


def _normalise(value: Any) -> Optional[str]:
    """把 ``owner/name`` 归一成小写；非法返回 None。"""
    if not isinstance(value, str) or "/" not in value:
        return None
    parts = _split(value)
    return "/".join(parts) if parts else None


# --------------------------------------------------------------------------- #
# 可写仓清单：进程内缓存 + 显式失效
# --------------------------------------------------------------------------- #
#: ``None`` == 还没查过；``set()`` == 查过但没有可写仓（也视为「已知为空」）。
_WRITABLE_CACHE: List[Optional[Set[str]]] = []
#: 最近一次枚举的来源说明（``api`` / ``disabled`` / ``error``），给 describe 用。
_WRITABLE_SOURCE: List[str] = []

#: 最近一次枚举的仓库名（区分大小写，用于按 owner 还原文件夹名）。
_WRITABLE_NAMES: List[str] = []
#: 最近一次枚举的星标：``{小写 owner/name: stars}``。
_WRITABLE_STARS: List[Dict[str, int]] = []
#: 最近一次枚举时各身份的仓数（``owner`` / ``organization_member`` / ``collaborator``）。
_WRITABLE_TIERS: List[Dict[str, int]] = []

ENV_DISABLE = "TYPOMASTER_WRITABLE_CHECK"
#: 测试注入用：形如 ``acme/a,acme/b``；设为空串表示「已知没有任何可写仓」。
ENV_WRITABLE_LIST = "TYPOMASTER_WRITABLE_REPOS"


def _remember_rows(rows: Iterable[Any], found: Set[str]) -> None:
    """把清单按「可写顺序」记下来，供扫描按价值挑仓。"""
    names: List[str] = []
    stars: Dict[str, int] = {}
    for repo in rows:
        if not isinstance(repo, dict):
            continue
        if repo.get("archived") or repo.get("fork"):
            continue
        if not (repo.get("permissions") or {}).get("push"):
            continue
        key = _normalise(repo.get("full_name") or "")
        if not key or key not in found:
            continue
        wanted = str(repo.get("name") or key.split("/", 1)[-1])
        names.append(f"{key.split('/', 1)[0]}/{wanted}")
        try:
            stars[key] = int(repo.get("stargazers_count") or 0)
        except (TypeError, ValueError):
            stars[key] = 0
    _WRITABLE_NAMES[:] = names
    _WRITABLE_STARS[:] = [stars]
    _WRITABLE_TIERS[:] = [{}]


def _env_rows(items: Set[str]) -> List[Dict[str, Any]]:
    """显式注入只有仓名，没有星标：全部按 0 星处理（排序时并列）。"""
    return [
        {"full_name": key, "name": key.split("/", 1)[1], "stargazers_count": 0,
         "permissions": {"push": True}}
        for key in sorted(items)
    ]


def _env_list() -> Optional[Set[str]]:
    """``TYPOMASTER_WRITABLE_REPOS`` 的显式注入（离线/测试/无 token 场景）。

    与 API 不同，显式注入意味着「这就是完整清单」，所以即使为空集也要返回，
    而不是当成「没配置」。
    """
    import os

    raw = os.getenv(ENV_WRITABLE_LIST)
    if raw is None:
        return None
    items = {k for k in (_normalise(p) for p in raw.split(",")) if k}
    return items


def _from_api(client: Any = None) -> Set[str]:
    """按 ``/user/repos`` 拉可写仓：``permissions.push`` 为真且非归档非 fork。

    只取前几页是不行的（真实账号 3578 个），所以按 affiliation 分批翻页；
    调用方只在 ``write_api`` 真被用到时才触发，且有进程内缓存。
    """
    import requests

    if client is None:
        from .github_client import GitHubClient, resolve_github_token

        token = resolve_github_token()
        if not token:
            return set()
        client = GitHubClient(token=token)
    has_request = hasattr(client, "_make_request")
    headers = {**getattr(client, "headers", {}),
               "Accept": "application/vnd.github+json"}

    result: Set[str] = set()
    names: List[str] = []
    stars: Dict[str, int] = {}
    # 「我是以什么身份拿到这个仓的」：owner / organization_member / collaborator。
    # 诊断用 —— agent 该往自己的仓写，还是往组织仓写，复盘的第一个问题就是这个。
    tiers: Dict[str, int] = {}
    base = "https://api.github.com/user/repos"
    for affiliation in ("owner", "organization_member", "collaborator"):
        params = {"affiliation": affiliation, "per_page": 100, "sort": "pushed"}
        for page in range(1, MAX_PAGES + 1):
            params["page"] = page
            if has_request:
                # 走 client 的请求层：单测能注入假客户端，不必真的连 GitHub。
                rows = client._make_request("GET", base, params=dict(params))
            else:
                response = requests.get(base, params=params, headers=headers, timeout=30)
                if response.status_code != 200:
                    rows = []
                else:
                    try:
                        rows = response.json()
                    except ValueError:
                        rows = []
            if not isinstance(rows, list) or not rows:
                break
            for repo in rows:
                if not isinstance(repo, dict):
                    continue
                if repo.get("archived") or repo.get("fork"):
                    continue
                if not (repo.get("permissions") or {}).get("push"):
                    continue
                key = _normalise(repo.get("full_name") or "")
                if not key:
                    continue
                if key not in result:
                    tiers[affiliation] = tiers.get(affiliation, 0) + 1
                result.add(key)
                # 保留原始大小写：`git/trees` 的路径区分大小写，扫描靠它还原仓名。
                original = str(repo.get("name") or key.split("/", 1)[1])
                names.append(f"{key.split('/', 1)[0]}/{original}")
                try:
                    stars[key] = int(repo.get("stargazers_count") or 0)
                except (TypeError, ValueError):
                    stars[key] = 0
            if len(rows) < 100:
                break
    _WRITABLE_NAMES[:] = names
    _WRITABLE_STARS[:] = [stars]
    _WRITABLE_TIERS[:] = [tiers]
    return result


def list_writable_repos(client: Any = None, *, refresh: bool = False) -> Optional[Set[str]]:
    """返回**可写仓清单**（小写 owner/name），用于展示/批量优先级，不做单仓判定。

    ``None`` 表示「拿不到 / 被关闭」—— 调用方必须把它当「不确定」处理，
    退回 opt-in 判据，而不是当成「一个都没有」。

    .. warning::
       ``/user/repos`` 是分页接口，真实账号有 3000+ 仓时按 ``pushed`` 排序翻页
       会出现漂移（实测漏掉过 ``cc11001100/typo-master``）。**不要**拿这份清单
       当提交闸门：判定某一个仓请用 :func:`check_writable`（它走单仓
       ``/repos/{owner}/{repo}`` 精确复核）。
    """
    import os

    if not refresh:
        if _WRITABLE_CACHE:
            return _WRITABLE_CACHE[0]
    injected = _env_list()
    if injected is not None:
        _WRITABLE_CACHE[:] = [injected]
        _WRITABLE_SOURCE[:] = ["env"]
        _remember_rows(_env_rows(injected), injected)
        return injected
    if os.getenv(ENV_DISABLE, "").strip().lower() in {"1", "true", "yes", "on"}:
        _WRITABLE_CACHE[:] = [None]
        _WRITABLE_SOURCE[:] = ["disabled"]
        _WRITABLE_NAMES.clear()
        _WRITABLE_STARS.clear()
        _WRITABLE_TIERS.clear()
        return None
    try:
        found = _from_api(client)
    except Exception:
        _WRITABLE_CACHE[:] = [None]
        _WRITABLE_SOURCE[:] = ["error"]
        _WRITABLE_NAMES.clear()
        _WRITABLE_STARS.clear()
        _WRITABLE_TIERS.clear()
        return None
    # 缓存命中判断用 `if _WRITABLE_CACHE`（列表非空），所以空集也能被正确缓存：
    # 「查过且确实一个可写仓都没有」与「还没查过」必须区分开。
    _WRITABLE_CACHE[:] = [found]
    _WRITABLE_SOURCE[:] = ["api"]
    return found


def writable_repo_names() -> List[str]:
    """最近一次清单里的仓库名（**保留大小写**，按 pull 顺序）。

    全量清单是 ``/user/repos?sort=pushed`` 的结果，所以顺序本身就是「近期活跃优先」。
    API 未返回 ``name`` 时退回 owner 段（大写形式对 GitHub 无副作用）。
    """
    if not _WRITABLE_NAMES and _WRITABLE_CACHE and _WRITABLE_CACHE[0] is not None:
        return [key.split("/", 1)[0].upper() + "/" + key.split("/", 1)[1]
                for key in _WRITABLE_CACHE[0]]
    return list(_WRITABLE_NAMES)


def writable_repo_stars() -> Dict[str, int]:
    """最近一次清单里的星标 ``{小写 owner/name: stars}``（未知的按 0 计）。"""
    return dict(_WRITABLE_STARS[0]) if _WRITABLE_STARS else {}


def ranked_writable_repos(
    *,
    client: Any = None,
    limit: int = 40,
    min_stars: int = 0,
    skip: Optional[Set[str]] = None,
) -> List[str]:
    """按「值得先看」的顺序挑可写仓，供扫描使用。

    排序看三件事，全部来自清单本身（不额外打 API）：

    1. **仓级战绩**（``pr_memory.outcome_by_repo``）：合并过的仓更可能再被接受；
       被拒/被关过的先压后（它们本来也会被 ``should_skip_repo`` 挡掉）。
    2. **星标**：在可写仓里，维护者越在意、文档越可能被读的仓价值越高。
    3. **近期活跃**：``sort=pushed`` 的顺序即优先级。

    这里**不做单仓权限判定**：扫描只是发现候选，真正的放行由提交前的
    ``check_candidate(repo_gate=True)`` 做（它走精确复核）。
    """
    names = writable_repo_names()
    if not names:
        return []
    stars_map = writable_repo_stars() or None
    if stars_map is None and client is not None:
        # 直接传入 client（清单由调用方提供）时，星标按需查一次仓库元信息。
        stars_map = {}
        for name in names:
            parts = _split(name)
            if not parts:
                continue
            try:
                info = client.get_repository(parts[0], parts[1])
            except Exception:
                continue
            if isinstance(info, dict) and not info.get("message"):
                try:
                    stars_map["/".join(parts)] = int(info.get("stargazers_count") or 0)
                except (TypeError, ValueError):
                    stars_map["/".join(parts)] = 0
    try:
        from . import pr_memory as _pr_memory

        outcomes = _pr_memory.outcome_by_repo()
    except Exception:  # pragma: no cover - 账本损坏不阻断挑选
        outcomes = {}

    # 去重：``/user/repos`` 按比对名称（大小写不敏感），不按原始字符串。
    # 实测清单里同一仓会以 ``jsrei/ast-hook-for-js-RE`` 与 ``JSREI/...`` 两种
    # 拼写各出现一次，按字符串去重后排序视图里同一个仓占两行，用户没法对账。
    names = list(names)
    seen: Set[str] = set()
    unique: List[str] = []
    for name in names:
        key = _normalise(name)
        if not key or key in seen:
            continue
        seen.add(key)
        unique.append(name)
    names = unique
    skipped = {_normalise(x) for x in (skip or set()) if _normalise(x)}

    def sort_key(index_name: tuple) -> tuple:
        idx, name = index_name
        key = _normalise(name) or name.lower()
        # 账本里的仓名大小写不一定与清单一致：两种写法都查一次。
        record = (outcomes or {}).get(name) or (outcomes or {}).get(key) or {}
        merged = int(record.get("merged") or 0)
        rejected = int(record.get("rejected") or 0)
        stars = int((stars_map or {}).get(key) or 0)
        # merged 越多次越优先；有拒绝记录的直接压到后半段。
        return (0 if merged > 0 else 1 if rejected == 0 else 2, -merged, -stars, idx)

    candidates = [
        (idx, name) for idx, name in enumerate(names)
        if (_normalise(name) or "") not in skipped
    ]
    picked: List[str] = []
    for _idx, name in sorted(candidates, key=sort_key):
        if min_stars:
            stars = int((stars_map or {}).get(_normalise(name) or "") or 0)
            if stars and stars < min_stars:
                continue
        picked.append(name)
        if len(picked) >= max(1, int(limit)):
            break
    return picked


#: 单仓 push 权限的进程内缓存：``{owner/name: bool | None}``（None = 查询失败）。
_PUSH_CACHE: Dict[str, Optional[bool]] = {}


def repo_push_permission(repo: str, *, client: Any = None) -> Optional[bool]:
    """单个仓库的 push 权限，**精确**查询 ``/repos/{owner}/{repo}``。

    与全量清单不同，这个调用不受分页漂移影响：判定「这一个仓能不能写」时
    只有它算数。返回 ``True`` / ``False`` / ``None``（查询失败——调用方必须
    当成「不确定」，不能当成「无权」）。
    """
    parts = _split(repo)
    if not parts:
        return None
    key = "/".join(parts)
    if key in _PUSH_CACHE:
        return _PUSH_CACHE[key]
    value: Optional[bool] = None
    try:
        if client is None:
            from .github_client import GitHubClient, resolve_github_token

            # 必须显式带 token：GitHubClient() 默认是匿名客户端，
            # 匿名请求拿不到登录名，会把「自己的仓」误判成他人仓。
            client = GitHubClient(token=resolve_github_token())
        info = client.get_repository(parts[0], parts[1])
        if isinstance(info, dict) and not info.get("status_code") and not info.get("message"):
            perms = info.get("permissions")
            if isinstance(perms, dict) and perms:
                # 自己/组织仓会带 permissions；他人仓不返回该字段。
                value = any(bool(perms.get(k)) for k in ("admin", "maintain", "push"))
            elif info.get("full_name"):
                # 他人仓：owner 恰好是登录名时才可能是自己的（GitHub 用户名全局唯一），
                # 否则没有 push 权限。这里不猜「可能」，只按身份事实。
                try:
                    login = client.get_authenticated_user() or ""
                except Exception:  # pragma: no cover
                    login = ""
                login = str(login).strip().lower()
                if login:
                    value = parts[0] == login
    except Exception:  # pragma: no cover - 网络问题按「不确定」处理
        value = None
    _PUSH_CACHE[key] = value
    return value


def reset_push_cache() -> None:
    """测试用：丢掉单仓权限缓存。"""
    _PUSH_CACHE.clear()


def reset_writable_cache() -> None:
    """测试用：丢掉进程内缓存与来源说明。"""
    _WRITABLE_CACHE.clear()
    _WRITABLE_SOURCE.clear()
    _WRITABLE_TIERS.clear()


def writable_source() -> str:
    """最近一次清单的来源（``env``/``api``/``disabled``/``error``/空串）。"""
    return _WRITABLE_SOURCE[0] if _WRITABLE_SOURCE else ""


# --------------------------------------------------------------------------- #
# 判定
# --------------------------------------------------------------------------- #
@dataclass
class WritableDecision:
    """一次「这个仓我们能不能写」的判定。

    ``code`` 是稳定字符串（``writable`` / ``not_writable`` / ``opted_in`` /
    ``blocked_by_user``）；``writable_known`` 说明这次判定是建立在「拿到了
    真实可写清单」之上，还是退回了 opt-in 判据 —— 后者时拒绝理由要说清「不确定」，
    而不是谎称这个仓不可写。
    """

    allowed: bool
    code: str
    reason: str = ""
    repo: str = ""
    writable_known: bool = False
    via: str = ""

    def as_dict(self) -> Dict[str, Any]:
        return {
            "allowed": self.allowed,
            "code": self.code,
            "reason": self.reason,
            "repo": self.repo,
            "writable_known": self.writable_known,
            "via": self.via,
        }


def writable_check_disabled() -> bool:
    """``TYPOMASTER_WRITABLE_CHECK`` 打开时，整条 push 权限查询都不做。

    为什么需要这个开关：默认判定会打 ``/user/repos``（3000+ 仓要翻几十页、上百秒）
    和单仓 ``/repos``。单测与离线场景不能真连 GitHub，打开后判定退回 opt-in 判据，
    行为与 2027-01-01 的旧版一致。
    """
    import os

    return os.getenv(ENV_DISABLE, "").strip().lower() in {"1", "true", "yes", "on"}


def check_writable(repo: str, *, client: Any = None, writable: Any = None,
                   login: Optional[str] = None) -> WritableDecision:
    """判定 ``repo`` 是否可以写。

    判定顺序：

    1. 用户级屏蔽（可写不等于愿意写）。
    2. 已知清单命中 → 放行（``via=writable_list``）。清单只用来**快速放行**，
       不用来拒绝：分页漂移会漏仓（实测漏过 ``cc11001100/typo-master``）。
    3. 单仓 ``/repos/{owner}/{repo}`` 精确查 push 权限（``via=push_permission``）。
    4. 确认无 push 权限 → **拒绝**。这不是保守过头：2027-01-01 审计已实证
       「往没有 push 权限的陌生仓提 1~2 行修复」合并率 10.9%，且这是维护者
       明确点名的骚扰来源。确实要贡献这类仓，走显式 opt-in，不能默认放开。
    5. 都查不到 → 退回 :mod:`contribution_scope` 的 opt-in 判据，
       ``writable_known=False`` 并在理由里说明「不确定」。

    ``login`` 是调用方已知的登录名（闸门从用户绑定账号拿到时就传进来）：
    opt-in 回退路径要用它判「是不是自己的仓」，不传就会退回 ``/user`` 请求。
    """
    parts = _split(repo)
    if not parts:
        return WritableDecision(False, NOT_WRITABLE, "仓库名不是 owner/name 形式", repo=repo)
    full = "/".join(parts)

    offline = writable_check_disabled()

    # 0. 用户级屏蔽最先判：可写不等于愿意写，离线判据也不例外
    #    （opt-in 名单恰好放行一个用户已经明说「别碰」的仓时仍然要拦）。
    try:
        from . import repo_blocklist

        blocked = repo_blocklist.blocked_reason(full)
    except Exception:  # pragma: no cover
        blocked = None
    if blocked:
        return WritableDecision(False, BLOCKED_BY_USER, blocked, repo=full, via="blocklist")

    # 0.5 已显式关闭 push 权限查询（单测 / 无 token 的离线场景）：屏蔽之后
    #     整条判定退回 opt-in 判据，不再触网。放在这里是为了让「自己的仓」
    #     离线时也能命中 OWN_REPO，而不是前一步都没依据就被判死。
    if offline:
        return _decide_by_optin(full, client=client, login=login)

    # 2. 已知清单命中即可放行（只放行、不拒绝）。
    if writable is None:
        writable = list_writable_repos(client)
    if writable is not None and full in writable:
        return WritableDecision(True, WRITABLE, "", repo=full,
                                writable_known=True, via="writable_list")

    # 3. 单仓精确复核：清单没命中（或清单不可用）时，绝不靠清单判死。
    permission = repo_push_permission(full, client=client)
    if permission is True:
        return WritableDecision(True, WRITABLE, "", repo=full,
                                writable_known=True, via="push_permission")
    if permission is False:
        return WritableDecision(
            False,
            NOT_WRITABLE,
            (
                f"{full} 没有 push 权限。往不可写的陌生仓提 1~2 行修复已被审计证明"
                "是骚扰（46 条模板 PR 仅合并 5 条）；确需贡献请先显式 opt-in。"
            ),
            repo=full,
            writable_known=True,
            via="push_permission",
        )

    # 4. 清单不可用 / 权限查不到：退回 opt-in 判据，宁紧不松。
    return _decide_by_optin(full, client=client, login=login, extra="未命中可写清单、单仓权限查询未通过")


def _decide_by_optin(full: str, *, client: Any = None, login: Optional[str] = None,
                     extra: str = "") -> WritableDecision:
    """退回 :mod:`contribution_scope` 的 opt-in 判据（``writable_known=False``）。

    身份不明、opt-in 名单读坏时一律拒绝：往陌生仓提交是不可逆的外向操作，
    宁可少提一条。

    判定**码**原样沿用旧口径（``own_repo`` / ``opted_in`` / ``not_opted_in`` /
    ``blocked_by_user``）：这条路径的全部意义就是「拿不到 push 事实，退回 2027-01-01
    的判据」，所以对外也应当说同一种话。是否建立在真实可写事实之上，由
    ``writable_known=False`` 与 ``via="optin"`` 标明，不靠改写判定码来暗示——
    否则「自己的仓」在离线时会显示成 ``not_writable``，前端和 agent 会把
    「我碰不了自己的仓」当成结论。
    """
    try:
        from . import contribution_scope

        decision = contribution_scope.check_contributable(full, login=login, client=client)
    except Exception as exc:  # pragma: no cover
        return WritableDecision(False, NOT_WRITABLE, f"无法判定是否可写：{exc}",
                                repo=full, writable_known=False, via="optin")
    if decision.allowed:
        return WritableDecision(True, decision.code or OPTED_IN, "", repo=full,
                                writable_known=False, via="optin")
    reason = decision.reason or "无可写依据"
    if extra:
        # 说清这次拒绝**没有**建立在真实 push 事实之上：否则用户会以为
        # 「确认不可写」，而实际上可能只是清单/权限没拿到。
        reason = f"{full} 暂不可写：{extra}（{reason}）。判定依据不完整，不确定。"
    return WritableDecision(
        False,
        decision.code or NOT_WRITABLE,
        reason,
        repo=f"{decision.repo or full}",
        writable_known=False,
        via="optin",
    )


def describe(repo: str, *, client: Any = None, writable: Any = None,
             login: Optional[str] = None) -> Dict[str, Any]:
    """判定 + 全景（不抛异常）：给对话/工作流入口解释「能不能碰、为什么」。

    ``login`` 没传时解析一次（走 ``/user`` 或本机凭据，失败按「身份不明」
    fail closed），并把**解析到的**登录名回给调用方：它可能来自 token 而不是
    调用方，不回传的话前端只能显示 ``None``。
    """
    if login is None:
        try:
            from . import contribution_scope

            login = contribution_scope._login(client)
        except Exception:  # pragma: no cover - describe 永不抛
            login = None
    # 跟判定同一口径（GitHub 登录名不区分大小写）。
    login = login.strip().lower() if isinstance(login, str) and login.strip() else None
    if writable is None:
        try:
            writable = list_writable_repos(client)
        except Exception:  # pragma: no cover
            writable = None
    # 来源必须在清单解析之后再读：先读会永远是上一次（或空）的值。
    source = writable_source()
    decision = check_writable(repo, client=client, writable=writable, login=login)
    return {
        "decision": decision.as_dict(),
        "login": (login or None),
        "writable_known": writable is not None,
        "writable_count": (len(writable) if writable is not None else None),
        "writable_source": source,
    }


#: 可写仓清单导出：给 CLI / 对话做「我到底能碰哪些仓」的自查，只读不提交。
MAX_SUGGESTED_REPOS = 40


def suggested_repos(*, client: Any = None, limit: int = MAX_SUGGESTED_REPOS,
                    min_stars: int = 0) -> Dict[str, Any]:
    """把「这一轮最值得看的可写仓」连同星标/战绩一起给出来（不触网下单仓）。

    ``source`` 说明清单从哪来（``api`` / ``env`` / ``disabled`` / ``error``）：
    ``disabled`` 或 ``error`` 时 ``repos`` 必然为空，调用方应当据此告诉用户
    「不是没有仓，而是拿不到清单」。``ranked_writable_repos`` 的排序规则见其
    docstring（仓级战绩 → 星标 → 近期活跃）。
    """
    listed = list_writable_repos(client)
    source = writable_source()
    names = ranked_writable_repos(client=client, limit=limit, min_stars=min_stars) if listed else []
    stars = writable_repo_stars()
    try:
        from . import pr_memory as _memory

        outcomes = _memory.outcome_by_repo()
    except Exception:  # pragma: no cover - 账本损坏不影响列表
        outcomes = {}
    rows: List[Dict[str, Any]] = []
    for name in names:
        key = _normalise(name) or name.lower()
        record = (outcomes or {}).get(name) or (outcomes or {}).get(key) or {}
        rows.append({
            "repo": name,
            "stars": int((stars or {}).get(key) or 0),
            "merged": int(record.get("merged") or 0),
            "rejected": int(record.get("rejected") or 0),
            "pending": int(record.get("pending") or 0),
        })
    return {
        "source": source,
        "tiers": tiers(),
        "count": len(listed) if listed is not None else None,
        "repos": rows,
    }


def tiers() -> Dict[str, int]:
    """清单里各「我是怎么拿到这个仓」的身份分别有多少个（诊断用）。"""
    if not _WRITABLE_TIERS:
        return {}
    return dict(_WRITABLE_TIERS[0])


__all__ = [
    "WRITABLE",
    "NOT_WRITABLE",
    "OPTED_IN",
    "BLOCKED_BY_USER",
    "ENV_DISABLE",
    "ENV_WRITABLE_LIST",
    "WritableDecision",
    "list_writable_repos",
    "writable_repo_names",
    "writable_repo_stars",
    "ranked_writable_repos",
    "repo_push_permission",
    "reset_writable_cache",
    "reset_push_cache",
    "writable_source",
    "check_writable",
    "describe",
    "suggested_repos",
    "tiers",
]
