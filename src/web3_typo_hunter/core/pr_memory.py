"""
PR Memory — 记住每个仓库被蹭的结果，别再骚扰已经拒绝过我们的维护者。

设计目标（业务考量）：

1. **不重复骚扰**：同一仓库在冷却期内（默认 7 天）不再提 PR；被维护者明确
   拒绝/拉黑/关闭 PR 的仓库，直接进黑名单，永久不再碰。
2. **从结果学习**：记录每次 PR 的语言、文案来源（LLM/模板）、文件数、typo
   数量，以及之后回查到的状态（merged / closed / commented）。模板兜底
   占比高说明 PR 写得太死板，可以在选仓时避开这类仓库。
3. **可审计**：所有记录都是 JSONL，只存仓库名、PR 地址、状态、拒绝原因，
   不存文件内容、不存凭据，写盘前统一脱敏。

存储位置：
- 账本 ``data/pr_memory.jsonl``（追加写，一行一次提交/回查）
- 兼容旧账本 ``data/autopilot_pr_history.jsonl`` 的 ``kind=rejected`` 行
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

_SECRET = re.compile(r"(?:ghp_|gho_|ghs_|github_pat_|sk-)[A-Za-z0-9_\-]+")
_PULL_URL = re.compile(
    r"https://github\.com/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+/pull/\d+"
)

# 被拒绝后的冷却窗口：维护者关掉 PR / 抱怨后，同一仓库至少隔这么久再来。
REJECTION_COOLDOWN_DAYS = 30
# 同一仓库同时“待评审”的 PR 上限：超过就先别堆新的，等已有结果。
MAX_PENDING_PRS_PER_REPO = 2
# 全局每日 PR 上限：避免一天内对多个仓库连环骚扰。
DEFAULT_MAX_PRS_PER_DAY = 3

# 模板兜底占比超过这个值时，认为该仓库不接受模板化文案。
TEMPLATE_FALLBACK_WARN_RATIO = 0.6


def project_root() -> Path:
    """仓库根目录。本文件位于 src/web3_typo_hunter/core/。"""
    return Path(__file__).resolve().parents[3]


def discover_root() -> Path:
    """读取记忆时使用的项目根。测试可以换成临时目录。"""
    return project_root()


def memory_path() -> Path:
    """记忆账本。与 ``pr_history`` 的账本同目录，便于测试整体重定向。

    测试通过 monkeypatch ``pr_history.LEDGER_PATH`` 隔离到临时目录时，这里也会
    自动跟随，不会把测试夹具仓库写进真实数据目录。
    """
    try:
        from . import pr_history

        ledger = getattr(pr_history, "LEDGER_PATH", None)
        if isinstance(ledger, Path):
            return ledger.parent / "pr_memory.jsonl"
        if ledger is not None:
            return Path(ledger).parent / "pr_memory.jsonl"
    except Exception:  # pragma: no cover - fall back to the project data dir
        pass
    return discover_root() / "data" / "pr_memory.jsonl"


def _legacy_ledger_path() -> Path:
    try:
        from . import pr_history

        ledger = getattr(pr_history, "LEDGER_PATH", None)
        if ledger is not None:
            return Path(ledger)
    except Exception:  # pragma: no cover
        pass
    return discover_root() / "data" / "autopilot_pr_history.jsonl"


def _now() -> datetime:
    return datetime.now(timezone.utc)


# ---------------------------------------------------------------------- #
# 记录
# ---------------------------------------------------------------------- #
@dataclass
class PRMemoryEntry:
    """一次 PR 提交或一次状态回查。"""

    repo: str
    status: str  # created | merged | closed | rejected | blocked | unknown
    pr_url: Optional[str] = None
    path: Optional[str] = None
    typo: Optional[str] = None
    kind: str = "typo"
    language: Optional[str] = None
    content_source: Optional[str] = None  # llm | fallback
    files_changed: int = 0
    recorded_at: str = field(default_factory=lambda: _now().isoformat())
    reason: Optional[str] = None
    comments: int = 0
    title: Optional[str] = None
    #: PR 正文（截断保存）。存它只有一个用途：让闸门能判断「这条新文案是不是
    #: 上一份模板的又一个副本」，以及给 PRContentWriter 提供本仓真实语气样本。
    body: Optional[str] = None

    def as_dict(self) -> Dict[str, Any]:
        return {
            "repo": self.repo,
            "status": self.status,
            "pr_url": self.pr_url,
            "path": self.path,
            "typo": self.typo,
            "kind": self.kind,
            "language": self.language,
            "content_source": self.content_source,
            "files_changed": self.files_changed,
            "recorded_at": self.recorded_at,
            "reason": _scrub(self.reason),
            "comments": self.comments,
            "title": _scrub(self.title),
            "body": _scrub(_cap_body(self.body)),
        }


def _scrub(value: Optional[str]) -> Optional[str]:
    if not isinstance(value, str):
        return value
    return _SECRET.sub("[redacted]", value)


#: 正文落账本时的上限。完整 PR 正文偶尔上万字，没必要把账本撑大：
#: 闸门比相似度只需要骨架，风格样本也只用开头几段。
_MAX_BODY_CHARS = 4000


def _cap_body(body: Optional[str]) -> Optional[str]:
    if not isinstance(body, str):
        return body
    if len(body) <= _MAX_BODY_CHARS:
        return body
    return body[:_MAX_BODY_CHARS] + "…"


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


def _append(path: Path, entry: Dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(entry, ensure_ascii=False) + "\n")


# ---------------------------------------------------------------------- #
# 写入
# ---------------------------------------------------------------------- #
def remember_pr(
    *,
    repo: str,
    pr_url: Optional[str],
    kind: str = "typo",
    path: Optional[str] = None,
    typo: Optional[str] = None,
    language: Optional[str] = None,
    content_source: Optional[str] = None,
    files_changed: int = 0,
    title: Optional[str] = None,
    body: Optional[str] = None,
) -> None:
    """记录一次成功创建的 PR（用于冷却与文案质量统计）。"""
    if not isinstance(repo, str) or "/" not in repo:
        return
    entry = PRMemoryEntry(
        repo=repo,
        status="created",
        pr_url=pr_url if _valid_pr_url(pr_url) else None,
        path=path,
        typo=typo,
        kind=kind,
        language=language,
        content_source=content_source,
        files_changed=files_changed,
        title=title,
        body=body,
    )
    _append(memory_path(), entry.as_dict())


def remember_rejection(
    repo: str, reason: str, *, pr_url: Optional[str] = None, status: str = "rejected"
) -> None:
    """记录维护者明确拒绝：拉黑、关闭 PR、评论抱怨。

    同一仓库已有更强的拒绝记录时不重复写；重复的普通拒绝也只写一次。
    """
    if not isinstance(repo, str) or "/" not in repo:
        return
    if not isinstance(reason, str) or not reason.strip():
        return
    reason = reason.strip()
    # 显式“learned”理由（来自维护者评论）总是追加，让最新真实原因覆盖旧的泛化原因。
    if not reason.startswith("maintainer comment:"):
        existing = repo_memory(repo)
        if existing.get("blocked") and status not in {"blocked"}:
            return
        if existing.get("blocked") and existing.get("reason") == reason:
            return
    _append(
        memory_path(),
        PRMemoryEntry(repo=repo, status=status, pr_url=_valid_pr_url(pr_url),
                      reason=reason).as_dict(),
    )


def remember_pr_state(
    repo: str,
    pr_url: str,
    *,
    state: str,
    merged: bool = False,
    comments: int = 0,
    reason: Optional[str] = None,
    title: Optional[str] = None,
) -> None:
    """回查 PR 状态后写入账本。

    ``state`` 取 GitHub 的 open/closed；``merged`` 为 True 时记 merged。
    关闭且未合并视为维护者说“不”，自动进入拒绝列表（除非只是被我们关闭）。
    """
    if not isinstance(repo, str) or "/" not in repo:
        return
    if not _valid_pr_url(pr_url):
        return
    if merged:
        status = "merged"
    elif str(state).lower() == "closed":
        status = "rejected"
        reason = reason or "maintainer closed this pull request without merging"
    else:
        status = "open"
    _append(
        memory_path(),
        PRMemoryEntry(repo=repo, status=status, pr_url=pr_url,
                      comments=max(0, int(comments)), reason=reason,
                      title=title).as_dict(),
    )


def _valid_pr_url(url: Optional[str]) -> bool:
    return isinstance(url, str) and bool(_PULL_URL.fullmatch(url.strip()))


# ---------------------------------------------------------------------- #
# 读取 / 判定
# ---------------------------------------------------------------------- #
def _all_rows() -> List[Dict[str, Any]]:
    rows = _read_jsonl(memory_path())
    # 兼容旧账本里的 kind=rejected 行，把它们当作拒绝记录。
    for row in _read_jsonl(_legacy_ledger_path()):
        if row.get("kind") == "rejected":
            rows.append({
                "repo": row.get("repo"),
                "status": "rejected",
                "reason": row.get("reason"),
                "recorded_at": row.get("recorded_at") or "",
            })
    return rows


def _parse_time(value: Any) -> Optional[datetime]:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _status_rank(status: str) -> int:
    """越靠后越“重”：blocked > rejected > created/merged/open。"""
    order = {"created": 0, "open": 0, "merged": 1, "rejected": 2, "blocked": 3}
    return order.get(status, 0)


def outcome_by_repo() -> Dict[str, Dict[str, int]]:
    """一次性汇总所有仓库的战绩：``{repo: {merged, rejected, pending}}``。

    排序层要给同一批候选排序时逐个 ``repo_memory()`` 会把整本账读 N 遍；
    这里只读一遍账本，把 merged / rejected(含 blocked) / 尚未终结的条数分开计。
    ``pending`` 是 ``created`` 且还没有对应终结记录的条数，用来区分“提过但没结果”
    和“提过并被拒”——前者不该被当成负样本。
    账本损坏的行直接跳过；读不出来就返回空（调用方按“无战绩”处理）。
    """
    try:
        rows = _all_rows()
    except Exception:  # pragma: no cover - 账本读挂时排序照常
        return {}
    terminal_urls: Dict[str, set] = {}
    for row in rows:
        status = str(row.get("status") or "").lower()
        url = row.get("pr_url")
        if status in {"merged", "rejected", "blocked", "open"} and url:
            terminal_urls.setdefault(str(row.get("repo") or ""), set()).add(url)
    result: Dict[str, Dict[str, int]] = {}
    for row in rows:
        repo = row.get("repo")
        if not isinstance(repo, str) or "/" not in repo:
            continue
        bucket = result.setdefault(repo, {"merged": 0, "rejected": 0, "pending": 0})
        status = str(row.get("status") or row.get("kind") or "created").lower()
        if status in {"created", "open"}:
            url = row.get("pr_url")
            if not (url and url in terminal_urls.get(repo, set())):
                bucket["pending"] += 1
        elif status == "merged":
            bucket["merged"] += 1
        elif status in {"rejected", "blocked"}:
            bucket["rejected"] += 1
    return result



def repo_memory(repo: str) -> Dict[str, Any]:
    """汇总一个仓库的记忆。

    Returns:
        blocked: 是否永久拉黑
        reason: 拒绝原因（若有）
        cooldown_active: 是否仍在冷却期
        cooldown_until: 冷却结束时间（ISO）
        last_pr_at: 最近一次提交时间
        prs_created: 提交过的 PR 数
        template_ratio: 模板兜底文案占比
        merged / rejected: 对应次数
    """
    result: Dict[str, Any] = {
        "repo": repo,
        "blocked": False,
        "reason": None,
        "cooldown_active": False,
        "cooldown_until": None,
        "last_pr_at": None,
        "prs_created": 0,
        "merged": 0,
        "rejected": 0,
        "template_drafts": 0,
        "llm_drafts": 0,
        "template_ratio": 0.0,
        "entries": 0,
        "merged_titles": [],
        "rejected_titles": [],
        "past_bodies": [],
        "pending": 0,
    }
    if not isinstance(repo, str) or "/" not in repo:
        return result

    latest_reject: Optional[Dict[str, Any]] = None
    last_pr_at: Optional[datetime] = None
    rows_for_repo = [row for row in _all_rows() if row.get("repo") == repo]
    terminal_urls = {
        row.get("pr_url")
        for row in rows_for_repo
        if str(row.get("status")) in {"merged", "rejected", "blocked", "open"}
        and row.get("pr_url")
    }
    for row in rows_for_repo:
        if row.get("repo") != repo:
            continue
        result["entries"] += 1
        status = str(row.get("status") or row.get("kind") or "created").lower()
        if status == "created":
            result["prs_created"] += 1
            if row.get("pr_url") not in terminal_urls:
                result["pending"] += 1
            source = row.get("content_source")
            if source == "fallback":
                result["template_drafts"] += 1
            elif source == "llm":
                result["llm_drafts"] += 1
            past_body = _scrub(row.get("body"))
            if past_body:
                result["past_bodies"].append(past_body)
            when = _parse_time(row.get("recorded_at"))
            if when and (last_pr_at is None or when > last_pr_at):
                last_pr_at = when
        elif status in {"merged", "open"}:
            if status == "merged":
                result["merged"] += 1
            title = _scrub(row.get("title"))
            if title and title not in result["merged_titles"]:
                result["merged_titles"].append(title)
        elif status in {"rejected", "blocked"}:
            result["rejected"] += 1
            title = _scrub(row.get("title"))
            if title:
                result["rejected_titles"].append(title)
            when = _parse_time(row.get("recorded_at"))
            # 只看最近一次拒绝，用它的时间与原因。旧账本没有时间，按“最近”处理。
            if latest_reject is None:
                latest_reject = row
            else:
                latest_when = _parse_time(latest_reject.get("recorded_at"))
                if (when or _now()) >= (latest_when or datetime.min.replace(tzinfo=timezone.utc)):
                    latest_reject = row

    drafts = result["template_drafts"] + result["llm_drafts"]
    if drafts:
        result["template_ratio"] = round(result["template_drafts"] / drafts, 2)

    blocked = False
    reason: Optional[str] = None
    blocked_until: Optional[datetime] = None
    if latest_reject is not None:
        status = str(latest_reject.get("status") or latest_reject.get("kind") or "rejected").lower()
        reason = _scrub(latest_reject.get("reason")) or "maintainer rejected an earlier PR"
        when = _parse_time(latest_reject.get("recorded_at"))
        if status == "blocked":
            blocked = True
        else:
            # 被拒绝/被关 PR 后进入 30 天静默期，避免“上周才被关这周又来”。
            # 旧账本没时间戳时从当前时间起算，保证这类仓库同样被拦。
            base = when or _now()
            blocked_until = base + timedelta(days=REJECTION_COOLDOWN_DAYS)

    result["blocked"] = blocked
    result["reason"] = reason
    if last_pr_at is not None:
        result["last_pr_at"] = last_pr_at.isoformat()
    if blocked_until is not None and _now() < blocked_until:
        result["cooldown_active"] = True
        result["cooldown_until"] = blocked_until.isoformat()
    return result


def prs_created_today() -> int:
    """今天已经创建了多少 PR（按记忆账本 created 记录，UTC 日界）。"""
    start = _now().replace(hour=0, minute=0, second=0, microsecond=0)
    count = 0
    for row in _read_jsonl(memory_path()):
        if row.get("status") != "created":
            continue
        when = _parse_time(row.get("recorded_at"))
        if when is not None and when >= start:
            count += 1
    return count


def daily_budget_exhausted(max_prs_per_day: int = DEFAULT_MAX_PRS_PER_DAY) -> bool:
    """今天创建的 PR 是否已达到上限。"""
    limit = max(1, int(max_prs_per_day))
    return prs_created_today() >= limit


def should_skip_repo(repo: str, *, create_pr: bool = True) -> Optional[str]:
    """提 PR 前的统一拦截。返回跳过原因，None 表示可以继续。

    优先级：
    1. 永久拉黑（维护者拉黑我们 / 明确拒绝）
    2. 拒绝后的静默期（30 天内被关过 PR / 被抱怨过）
    3. 待评审 PR 过多（避免同一仓库同时堆一堆未处理的 PR）；仅在实际提交时生效。

    干跑（create_pr=False）只受拉黑与拒绝静默期约束，便于随时重新审核。
    """
    memory = repo_memory(repo)
    if memory["blocked"]:
        return f"blacklisted: {memory['reason']}"
    if memory["cooldown_active"]:
        return (
            f"{memory['reason'] or 'recently rejected'}; "
            f"quiet until {memory['cooldown_until']}"
        )
    if create_pr and memory["pending"] >= MAX_PENDING_PRS_PER_REPO:
        return (
            f"{memory['pending']} pull request(s) still awaiting review; "
            "wait for a result before sending another"
        )
    return None


def rejected_repos() -> Dict[str, str]:
    """兼容旧接口：返回被拒绝的仓库及原因。"""
    found: Dict[str, str] = {}
    for row in _all_rows():
        status = str(row.get("status") or row.get("kind") or "").lower()
        repo = row.get("repo")
        reason = _scrub(row.get("reason"))
        if status in {"rejected", "blocked"} and isinstance(repo, str) and "/" in repo:
            found.setdefault(repo, reason or "maintainer rejected an earlier PR")
    return found


def _pull_number_from_url(pr_url: str) -> Optional[int]:
    if not _valid_pr_url(pr_url):
        return None
    tail = pr_url.rstrip("/").rsplit("/", 1)[-1]
    return int(tail) if tail.isdigit() else None


def _repo_from_url(pr_url: str) -> Optional[str]:
    if not _valid_pr_url(pr_url):
        return None
    parts = pr_url.split("/")
    return f"{parts[3]}/{parts[4]}" if len(parts) >= 5 else None


def refresh_rejection_reasons(github: Any, limit_per_repo: int = 5) -> Dict[str, Any]:
    """回查被关闭 PR 的评论，把维护者真正说的话记下来。

    这是从“被拒”里学习的关键：与其猜原因，不如读维护者原话（例如
    “please stop opening typo PRs”“这是重复的”）。命令行/要求停止的
    评论会升级为 blocked。
    """
    rejected_urls = [
        row.get("pr_url")
        for row in _read_jsonl(memory_path())
        if str(row.get("status")) in {"rejected", "blocked"} and row.get("pr_url")
    ]
    checked = 0
    updated = 0
    first_error: Optional[str] = None
    getter = getattr(github, "get_pull_request_review_comments", None)
    if not callable(getter):
        return {"checked": 0, "updated": 0, "error": "review-comment lookup unavailable"}
    for pr_url in rejected_urls:
        number = _pull_number_from_url(pr_url)
        repo = _repo_from_url(pr_url)
        if not number or not repo:
            continue
        owner, name = repo.split("/", 1)
        try:
            comments = getter(owner, name, number, per_page=limit_per_repo)
        except Exception as exc:  # noqa: BLE001
            first_error = first_error or str(exc)
            continue
        if not isinstance(comments, list):
            message = comments.get("message") if isinstance(comments, dict) else None
            first_error = first_error or str(message or "comment lookup failed")
            continue
        checked += 1
        # 取第一条“要求停止/抱怨”的评论作为学习到的拒绝理由。
        learned = _stop_request_comment(comments)
        if learned:
            remember_rejection(repo, learned, pr_url=pr_url,
                               status="rejected")
            updated += 1
    return {"checked": checked, "updated": updated, "error": first_error}


_STOP_REQUEST_MARKERS = (
    "stop opening", "stop submitting", "stop sending", "please don't", "do not open",
    "don't open", "no more pull request", "not accept", "spam", "duplicate",
    "请勿提交", "不要再提", "停止提交", "重复", "垃圾",
)


def _stop_request_comment(comments: List[Dict[str, Any]]) -> Optional[str]:
    for comment in comments:
        body = str(comment.get("body") or "").lower()
        for marker in _STOP_REQUEST_MARKERS:
            if marker in body:
                return f"maintainer comment: {comment.get('body', '')[:300]}"
    return None


def learned_rejection_reasons() -> Dict[str, str]:
    """所有被记录下来的拒绝理由（来自关闭 PR 的评论或显式拒绝）。

    同一仓库取**最新**一条，让维护者评论这类具体原因覆盖泛化的“closed without merging”。
    """
    found: Dict[str, str] = {}
    for row in _all_rows():
        repo = row.get("repo")
        reason = _scrub(row.get("reason"))
        if isinstance(repo, str) and "/" in repo and reason:
            found[repo] = reason  # 后出现的覆盖先前的
    return found


def template_heavy_repos() -> List[str]:
    """模板兜底占比过高的仓库：说明我们过去的文案不够个性化。"""
    heavy: List[str] = []
    seen: set = set()
    for row in _all_rows():
        repo = row.get("repo")
        if not isinstance(repo, str) or "/" not in repo or repo in seen:
            continue
        seen.add(repo)
        memory = repo_memory(repo)
        if memory["template_ratio"] >= TEMPLATE_FALLBACK_WARN_RATIO and memory["prs_created"] >= 2:
            heavy.append(repo)
    return heavy


__all__ = [
    "PRMemoryEntry",
    "memory_path",
    "remember_pr",
    "remember_rejection",
    "remember_pr_state",
    "refresh_pr_states",
    "backfill_from_history",
    "refresh_rejection_reasons",
    "learned_rejection_reasons",
    "repo_memory",
    "should_skip_repo",
    "rejected_repos",
    "outcome_by_repo",
    "template_heavy_repos",
    "REJECTION_COOLDOWN_DAYS",
    "MAX_PENDING_PRS_PER_REPO",
    "DEFAULT_MAX_PRS_PER_DAY",
    "prs_created_today",
    "daily_budget_exhausted",
]


# ---------------------------------------------------------------------- #
# 状态回查：把过去提的 PR 状态写回记忆（merged / closed / comments）
# ---------------------------------------------------------------------- #
def refresh_pr_states(
    github: Any,
    repos: Optional[List[str]] = None,
    limit_per_repo: int = 10,
    all_created: bool = True,
) -> Dict[str, Any]:
    """回查本账号提过的 PR 状态并写入记忆。

    ``repos`` 为空时从账本里所有 ``created`` 记录的仓库去重后逐个回查。
    只记录“已经变化过”的结果，避免每轮把 open 状态重复写一遍。

    Returns:
        {"checked": 仓库数, "updated": 写回的条目数, "error": 首个失败原因或 None}
    """
    if repos is None:
        repos = sorted({
            row.get("repo")
            for row in _read_jsonl(memory_path())
            if row.get("status") == "created" and isinstance(row.get("repo"), str)
        })
    checked = 0
    updated = 0
    first_error: Optional[str] = None
    for repo in repos:
        if not isinstance(repo, str) or "/" not in repo:
            continue
        owner, name = repo.split("/", 1)
        try:
            pulls = github.get_own_pull_requests(owner, name, per_page=limit_per_repo)
        except Exception as exc:  # noqa: BLE001
            first_error = first_error or str(exc)
            continue
        if not isinstance(pulls, list):
            message = pulls.get("message") if isinstance(pulls, dict) else None
            first_error = first_error or str(message or "pull request lookup failed")
            continue
        checked += 1
        for pr in pulls[:limit_per_repo]:
            if not isinstance(pr, dict):
                continue
            url = pr.get("html_url")
            if not _valid_pr_url(url):
                continue
            if _already_recorded_state(url):
                continue
            reason = _rejection_reason(pr)
            merged = bool(pr.get("merged_at"))
            remember_pr_state(
                repo,
                url,
                state=str(pr.get("state") or ""),
                merged=merged,
                comments=int(pr.get("comments") or 0),
                reason=reason,
                title=str(pr.get("title") or "") or None,
            )
            # 同步到分类型进度记忆：PR 终态决定该仓库该维度的 stage。
            try:
                from .repo_progress import record_progress

                kind = _kind_for_pr_url(url) or "typo"
                stage = "merged" if merged else ("rejected" if reason else "pr_open")
                record_progress(repo, kind, stage, pr_url=url,
                                note=reason or ("merged" if merged else None))
            except Exception:  # pragma: no cover - progress is best effort
                pass
            updated += 1
    return {"checked": checked, "updated": updated, "error": first_error}


def backfill_from_history(limit: int = 50, root: Optional[Path] = None) -> Dict[str, Any]:
    """把旧账本 / 日志里出现过、但没进记忆的 PR 补成 ``created`` 行。

    为什么需要：``refresh_pr_states`` 只回查账本里 ``status == "created"`` 的仓库，
    所以一个 PR 只要当初没被 ``remember_pr`` 记下来，就永远查不到它的合并/关闭结果，
    既进不了价值指标的分母，也进不了反骚扰冷却。

    搜索范围由 ``root`` 决定（默认项目根，测试可指向临时目录），覆盖
    ``data/autopilot_pr_history.jsonl``、``data/*autopilot*.json`` 与日志里的 PR 地址。

    幂等：``pr_url`` 已在记忆账本里出现过的直接跳过，重复运行不会重复写。
    """
    from . import pr_history  # 延迟导入，避免环形依赖

    root = Path(root) if root is not None else _legacy_ledger_path().parent.parent
    try:
        saved = pr_history.collect_saved_pull_requests(root=root)
    except Exception as exc:  # noqa: BLE001 - 回填是尽力而为
        return {"found": 0, "backfilled": 0, "skipped": 0, "error": str(exc)}

    known_urls = {
        str(row.get("pr_url")).strip()
        for row in _read_jsonl(memory_path())
        if isinstance(row.get("pr_url"), str)
    }
    found = len(saved)
    backfilled = 0
    skipped = 0
    for item in saved:
        if backfilled >= max(0, int(limit)):
            skipped += 1
            continue
        url = item.get("pr_url")
        if not _valid_pr_url(url):
            skipped += 1
            continue
        cleaned = url.strip()
        if cleaned in known_urls:
            skipped += 1
            continue
        repo = item.get("repo")
        if not isinstance(repo, str) or "/" not in repo:
            # 日志里只捞到 PR 地址时，从 URL 反推仓库，别让这条记录丢掉。
            repo = _repo_from_url(cleaned)
        if not isinstance(repo, str) or "/" not in repo:
            skipped += 1
            continue
        _append(
            memory_path(),
            PRMemoryEntry(
                repo=repo,
                status="created",
                pr_url=cleaned,
                path=item.get("path") if isinstance(item.get("path"), str) else None,
                typo=item.get("typo") if isinstance(item.get("typo"), str) else None,
            ).as_dict(),
        )
        known_urls.add(cleaned)
        backfilled += 1
    return {"found": found, "backfilled": backfilled, "skipped": skipped, "error": None}


def _kind_for_pr_url(pr_url: str) -> Optional[str]:
    """从账本里该 PR 的 created 记录推断蹭点类型。"""
    for row in _read_jsonl(memory_path()):
        if row.get("pr_url") == pr_url and row.get("kind"):
            return str(row.get("kind"))
    return None


def _already_recorded_state(pr_url: str) -> bool:
    for row in _read_jsonl(memory_path()):
        if row.get("pr_url") == pr_url and str(row.get("status")) in {
            "merged", "rejected", "blocked", "open"
        }:
            return True
    return False


def _rejection_reason(pr: Dict[str, Any]) -> Optional[str]:
    if pr.get("merged_at"):
        return None
    if str(pr.get("state") or "").lower() != "closed":
        return None
    state_reason = str(pr.get("state_reason") or "").lower()
    if state_reason in {"not_planned", "won_t_fix"}:
        return "maintainer closed this pull request as not planned"
    return "maintainer closed this pull request without merging"



