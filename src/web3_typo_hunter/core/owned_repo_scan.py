"""
Owned Repo Scan — 在自己能写的仓库里**定向**找错词，而不是全球搜索碰运气。

诊断 2027-01-02：真实干跑 4 个候选全部 ``foreign_repo``。原因不是闸门太严，
而是发现侧和授权侧各说各话 —— 发现侧用全球代码搜索（命中谁算谁，绝大多数是
陌生仓），授权侧只认「自己的仓」。两边一撞，产出必然是 0。

所以新增这条路径：从可用清单里挑仓库，用 git trees 一次列出全部 Markdown，
逐个 grep 已知错词，凑够聚合阈值就给出候选。

为什么不复用 `contribute_known_typos` 的搜索：那个函数对每个错词打一次
code search（每分钟 10 次配额，36 个词就是 36 次），这里一个仓库只要 1 次
trees + N 次文件读取，且**只在可写仓里找**，不会有搜索顺序偏置。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple

#: 单个仓库最多读几个 Markdown（README 太多的大仓不要一次读爆配额）。
MAX_DOCS_PER_REPO = 40
#: 一次扫描最多看几个仓库。
MAX_REPOS = 12


def _split(repo: str) -> Optional[Tuple[str, str]]:
    if not isinstance(repo, str) or "/" not in repo:
        return None
    owner, name = repo.split("/", 1)
    owner, name = owner.strip(), name.strip()
    if not owner or not name:
        return None
    return owner, name


def _doc_paths(tree: Any, *, limit: int = MAX_DOCS_PER_REPO) -> List[str]:
    """从 git trees 响应里挑 Markdown 文档，README 优先。"""
    if not isinstance(tree, dict) or tree.get("truncated"):
        return []
    blobs = [
        str(node.get("path") or "")
        for node in tree.get("tree") or []
        if node.get("type") == "blob"
    ]
    docs = [p for p in blobs if p.lower().endswith((".md", ".markdown", ".mdx"))]
    # README 优先：一个仓里最可能被维护者当成门面的就是它。
    docs.sort(key=lambda p: (0 if p.lower().startswith("readme") else 1, len(p), p))
    return docs[:limit]


def count_known_typos(text: str, known: Iterable[Tuple[str, str]],
                      *, pos_in_ranges: Any = None, path_like: Any = None) -> Dict[str, int]:
    """数清一段文本里所有已知错词的处数（跳过围栏代码块与路径样文本）。

    ``pos_in_ranges`` / ``path_like`` 由调用方传入（复用 orchestrator 的口径），
    保证「计数」与「替换」用同一套过滤规则 —— 两边口径不一致会让 after == before
    被当成没改动而整文件丢掉。
    """
    counts: Dict[str, int] = {}
    for wrong, _right in known:
        total = 0
        for match in re.finditer(rf"\b{wrong}\b", text, re.IGNORECASE):
            start = match.start()
            if pos_in_ranges is not None and pos_in_ranges(text, start):
                continue
            if path_like is not None and path_like(text, start):
                continue
            total += 1
        if total:
            counts[wrong] = total
    return counts


@dataclass
class RepoScan:
    """一个仓库的扫描结果。"""

    repo: str
    stars: int = 0
    docs_scanned: int = 0
    files: Dict[str, Dict[str, int]] = field(default_factory=dict)
    estimated_typos: int = 0
    error: str = ""

    def typo_counts(self) -> Dict[str, int]:
        """把 ``{path: {错词: 处数}}`` 压平成 ``{错词: 处数}``（用于日志与诊断）。"""
        totals: Dict[str, int] = {}
        for counts in self.files.values():
            for wrong, count in counts.items():
                totals[wrong] = totals.get(wrong, 0) + count
        return totals

    def as_candidate(self) -> Dict[str, Any]:
        parts = _split(self.repo)
        owner, name = parts if parts else ("", "")
        return {
            "repo": self.repo,
            "owner": owner,
            "repo_name": name,
            "stars": self.stars,
            "files": self.files,
            "estimated_typos": self.estimated_typos,
            "docs_scanned": self.docs_scanned,
        }


def scan_repo(
    repo: str,
    *,
    known_typos: Iterable[Tuple[str, str]],
    client: Any,
    max_docs: int = MAX_DOCS_PER_REPO,
    pos_in_ranges: Any = None,
    path_like: Any = None,
    filters_for: Any = None,
) -> RepoScan:
    """扫描单个可写仓库的 Markdown 文档，给出错词处数。

    任何一步失败都记进 ``error`` 并返回（``estimated_typos`` 保持 0）：
    列表页/媒体类型不认识、仓被清空、文档读不到，都不该把整轮扫描打断。

    ``filters_for`` 可选：``filters_for(text) -> (pos_in_ranges, path_like)``，
    由调用方按单个文件预先算出围栏区间（编排层就是这么用的，围栏只扫一遍）。
    """
    parts = _split(repo)
    if parts is None:
        return RepoScan(repo=repo, error="仓库名不是 owner/name 形式")
    owner, name = parts
    result = RepoScan(repo=repo)
    try:
        info = client.get_repository(owner, name)
        if isinstance(info, dict) and not info.get("status_code") and not info.get("message"):
            result.stars = int(info.get("stargazers_count") or 0)
            branch = info.get("default_branch") or "main"
        else:
            result.error = "repository not readable"
            return result
    except Exception as exc:
        result.error = f"repository lookup failed: {exc}"
        return result

    try:
        tree = client._make_request(
            "GET", f"{getattr(client, 'API_BASE', 'https://api.github.com')}"
                   f"/repos/{owner}/{name}/git/trees/{branch}?recursive=1"
        )
    except Exception as exc:
        result.error = f"tree lookup failed: {exc}"
        return result
    if not isinstance(tree, dict) or tree.get("truncated"):
        result.error = "repository tree unavailable or truncated"
        return result

    paths = _doc_paths(tree, limit=max_docs)
    if not paths:
        result.error = "no markdown docs"
        return result

    for path in paths:
        try:
            content = client.get_file_content(owner, name, path)
        except Exception:
            continue
        if not content or len(content) > 2_000_000:
            continue
        local_ranges, local_path_like = pos_in_ranges, path_like
        if filters_for is not None:
            try:
                local_ranges, local_path_like = filters_for(content)
            except Exception:  # pragma: no cover - 过滤失败就按不过滤数，不中断扫描
                local_ranges, local_path_like = pos_in_ranges, path_like
        counts = count_known_typos(
            content, known_typos, pos_in_ranges=local_ranges, path_like=local_path_like
        )
        if counts:
            result.files[path] = counts
            result.estimated_typos += sum(counts.values())
        result.docs_scanned += 1
    if not result.docs_scanned:
        result.error = "no readable docs"
    return result


def scan_writable_repos(
    repos: Iterable[str],
    *,
    known_typos: Iterable[Tuple[str, str]],
    client: Any,
    max_repos: int = MAX_REPOS,
    max_docs: int = MAX_DOCS_PER_REPO,
    pos_in_ranges: Any = None,
    path_like: Any = None,
    filters_for: Any = None,
) -> List[RepoScan]:
    """按顺序扫描多个可写仓库，返回有命中（或出错）的结果。

    只扫前 ``max_repos`` 个：code search 有配额，trees + 文件读取也有速率上限，
    一轮里把所有可写仓都扫一遍不现实，也不划算（先扫星标高、近期活跃的）。
    """
    scans: List[RepoScan] = []
    for repo in list(repos)[: max(1, int(max_repos))]:
        scan = scan_repo(
            repo, known_typos=known_typos, client=client, max_docs=max_docs,
            pos_in_ranges=pos_in_ranges, path_like=path_like, filters_for=filters_for,
        )
        if scan.estimated_typos or scan.error:
            scans.append(scan)
    return scans


__all__ = [
    "MAX_DOCS_PER_REPO",
    "MAX_REPOS",
    "RepoScan",
    "count_known_typos",
    "scan_repo",
    "scan_writable_repos",
]
