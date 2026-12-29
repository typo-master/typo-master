"""
Repo Blocklist — 用户级“别再碰这个仓库”名单。

与 ``pr_memory`` 的自动拉黑不同：这是用户显式屏蔽，优先级最高，
**在分析阶段就拦截**（连 clone / 评分 / 扫描都不做），更不会提 PR。

两种粒度的记录：
- ``repo``：整个 owner/name 屏蔽
- ``owner``：整个组织屏蔽（表单里传 ``acme`` 或 ``acme/*``）

支持屏蔽原因与有效期（``expires_at`` 为空表示永久）。存储
``data/repo_blocklist.jsonl``，一行一个屏蔽项，删除即恢复。
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional


def project_root() -> Path:
    return Path(__file__).resolve().parents[3]


def discover_root() -> Path:
    return project_root()


def blocklist_path() -> Path:
    """屏蔽名单，跟随 pr_history 账本目录以便测试隔离。"""
    try:
        from . import pr_history

        ledger = getattr(pr_history, "LEDGER_PATH", None)
        if ledger is not None:
            return Path(ledger).parent / "repo_blocklist.jsonl"
    except Exception:  # pragma: no cover
        pass
    return discover_root() / "data" / "repo_blocklist.jsonl"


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


@dataclass
class BlockEntry:
    scope: str  # "repo" | "owner"
    target: str  # owner/name 或 owner
    reason: Optional[str] = None
    expires_at: Optional[str] = None
    created_at: str = field(default_factory=lambda: _now().isoformat())

    def as_dict(self) -> Dict[str, Any]:
        return {
            "scope": self.scope,
            "target": self.target,
            "reason": self.reason,
            "expires_at": self.expires_at,
            "created_at": self.created_at,
        }


def _parse_time(value: Optional[str]) -> Optional[datetime]:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def block(
    target: str,
    *,
    reason: Optional[str] = None,
    days: Optional[int] = None,
) -> Dict[str, Any]:
    """屏蔽一个仓库或组织。

    Args:
        target: ``owner/name`` 屏蔽该仓库；``owner`` 或 ``owner/*`` 屏蔽整个组织
        reason: 让用户以后看得懂的原因
        days: 有效期天数；None 为永久

    Returns:
        写入的屏蔽项。
    """
    normalized = (target or "").strip()
    if not normalized:
        raise ValueError("target is required")
    if normalized.endswith("/*"):
        scope, target_key = "owner", normalized[:-2]
    elif "/" in normalized:
        scope, target_key = "repo", normalized
    else:
        scope, target_key = "owner", normalized
    if not target_key:
        raise ValueError("invalid target")
    expires_at = None
    if days is not None:
        expires_at = (_now() + timedelta(days=max(0, int(days)))).isoformat()
    entry = BlockEntry(scope=scope, target=target_key, reason=reason, expires_at=expires_at)
    path = blocklist_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(entry.as_dict(), ensure_ascii=False) + "\n")
    return entry.as_dict()


def unblock(target: str) -> int:
    """解除屏蔽（精确匹配 repo 或 owner）。返回删除条数。

    追加写的账本无法就地删除，这里用“撤销记录”折叠：写入一条
    ``{"scope": "unblock"}``，读取时把更早的同目标屏蔽作废。
    """
    normalized = (target or "").strip()
    if not normalized:
        return 0
    if normalized.endswith("/*"):
        scope, key = "owner", normalized[:-2]
    elif "/" in normalized:
        scope, key = "repo", normalized
    else:
        scope, key = "owner", normalized
    removed = 1 if _active_entry(scope, key) else 0
    path = blocklist_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps({"scope": scope, "target": key, "unblocked": True,
                                 "created_at": _now().isoformat()}, ensure_ascii=False) + "\n")
    return removed


def _entries() -> List[Dict[str, Any]]:
    """按目标折叠出最终生效的屏蔽项。"""
    latest: Dict[tuple, Dict[str, Any]] = {}
    for row in _read_jsonl(blocklist_path()):
        scope = row.get("scope")
        target = row.get("target")
        if scope not in {"repo", "owner"} or not isinstance(target, str) or not target:
            continue
        key = (scope, target)
        if row.get("unblocked"):
            latest.pop(key, None)
            continue
        expiry = _parse_time(row.get("expires_at"))
        if expiry is not None and _now() >= expiry:
            latest.pop(key, None)
            continue
        latest[key] = row
    return list(latest.values())


def _active_entry(scope: str, target: str) -> Optional[Dict[str, Any]]:
    for row in _entries():
        if row.get("scope") == scope and row.get("target") == target:
            return row
    return None


def blocked_reason(repo: str) -> Optional[str]:
    """仓库是否被用户屏蔽。返回原因（含组织级），None 表示未屏蔽。

    优先返回仓库级屏蔽；其次组织级。用于**分析前的第一道拦截**。
    """
    if not isinstance(repo, str) or "/" not in repo:
        return None
    owner = repo.split("/", 1)[0]
    entry = _active_entry("repo", repo)
    if entry is None:
        entry = _active_entry("owner", owner)
    if entry is None:
        return None
    scope = entry.get("scope")
    reason = entry.get("reason") or "blocked by user"
    expires = entry.get("expires_at")
    suffix = f" (until {expires})" if expires else " (permanent)"
    label = "repository" if scope == "repo" else f"organization {owner}"
    return f"blocked {label}: {reason}{suffix}"


def is_blocked(repo: str) -> bool:
    return blocked_reason(repo) is not None


def list_blocks() -> List[Dict[str, Any]]:
    """当前生效的屏蔽项，按创建时间倒序。"""
    return sorted(_entries(), key=lambda r: str(r.get("created_at") or ""), reverse=True)


def filter_blocked(repos: List[str]) -> List[str]:
    """从候选仓库列表中剔除被屏蔽的。"""
    return [r for r in repos if isinstance(r, str) and not is_blocked(r)]


__all__ = [
    "block",
    "unblock",
    "blocked_reason",
    "is_blocked",
    "list_blocks",
    "filter_blocked",
    "blocklist_path",
]
