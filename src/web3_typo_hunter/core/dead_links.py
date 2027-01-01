"""
Dead Links — 文档里指向不存在目标的本地链接。

为什么单独成一条链路：错词修复的价值取决于维护者认不认，而死链是读者真的会
撞上的问题——README 里「详细说明见 docs/guide.md」指向一个已经被删掉的文件，
改一行就能修，不需要解释。但死链也是最容易误报的一类：

* **外链不判**。我们不联网，也不该替别人的服务器下结论。「这个站点 404 了」
  属于另外一条需要联网核实的链路，混进来只会把可复核的清单变成噪声。
* **代码块里的示例路径不判**。文档里大量出现 ``[example](./nowhere.md)``
  这种演示写法，扫它就是自找误报。
* **图片不算文本断链**。``![logo](assets/logo.png)`` 缺图确实难看，但它不是
  我们这条链路（改一行 Markdown 就能修）能解决的事，先不混进来。
* **仓库外的路径不跟**。``../../../etc/passwd`` 不是断链，是不该去读；
  标记 ``escapes_root`` 后直接判死，绝不尝试解析到仓库外面。

判定一律是「静态 + 可复核」：给出文件路径、行号、目标、类型和理由，让人能
照着去 GitHub 上点一下确认。

设计约束：**不联网、不读盘**。调用方通过 ``exists`` / ``read`` 两个回调把
仓库上下文注入进来，这一层只做 Markdown 解析与路径归一。
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Tuple
from urllib.parse import unquote

GITHUB_API_BASE_URL = "https://api.github.com"

__all__ = [
    "LinkTarget",
    "ScannedLink",
    "scan_markdown_links",
    "find_dead_links",
    "headings_of",
    "github_slug",
    "repo_file_exists",
    "scan_github_repo",
    "is_markdown_path",
    "anchor_forms",
]

# ```...``` / ~~~...~~~ 围栏代码块；行内代码只在提取链接时按段比较，不做正则替换。
_FENCE_RE = re.compile(r"(^|\n)([ \t]*)(`{3,}|~{3,})")
# 行内链接：[text](target) / ![alt](target)；target 里允许括号成对出现。
_INLINE_LINK_RE = re.compile(r"(!?)\[(?:[^\[\]]|\[[^\]]*\])*\]\(([^()\n]*(?:\([^()\n]*\)[^()\n]*)*)\)")
# 引用式定义：[label]: target "title"
_REF_DEF_RE = re.compile(r"(?m)^\s{0,3}\[([^\]]+)\]:\s*(?:<([^>]+)>|([^\s]+))")
# 引用式使用：[text][label] 与 [text][]（折叠式）
_REF_USE_RE = re.compile(r"!?\[(?:[^\[\]]|\[[^\]]*\])*\]\[([^\]]*)\]")
_HEADING_RE = re.compile(r"(?m)^(#{1,6})\s+(.*)$")
_INLINE_CODE_RE = re.compile(r"`([^`\n]*)`")
_HTTP_RE = re.compile(r"(?:https?|ftp)://", re.IGNORECASE)

@dataclass(frozen=True)
class LinkTarget:
    """一个链接目标：仓库内路径 + 可选锚点。"""

    path: str
    anchor: Optional[str] = None


@dataclass
class ScannedLink:
    """Markdown 里发现的一条链接及其静态判定。"""

    text: str
    target: LinkTarget
    line: int
    kind: str  # file | directory | anchor | external
    is_local: bool
    is_image: bool = False
    resolves: Optional[bool] = None
    escapes_root: bool = False
    reason: str = ""


def _strip_inline_code(line: str) -> str:
    """把行内代码换成等长空白，保证行号与列位置不变。"""
    def _blank(match: re.Match[str]) -> str:
        return " " * len(match.group(0))

    return _INLINE_CODE_RE.sub(_blank, line)


def _mask_code_fences(text: str) -> str:
    """把围栏代码块整段换成空行，保留行数（行号仍然对得上）。"""
    lines = text.splitlines(keepends=True)
    out: List[str] = []
    fence: Optional[str] = None
    for line in lines:
        stripped = line.lstrip()
        marker = stripped[:3]
        if fence is None and marker in {"```", "~~~"}:
            fence = marker
            out.append("\n" if line.endswith("\n") else "")
            continue
        if fence is not None:
            if stripped.startswith(fence):
                fence = None
            out.append("\n" if line.endswith("\n") else "")
            continue
        out.append(line)
    return "".join(out)


def github_slug(heading: str) -> str:
    """GitHub 生成标题锚点的规则（够我们判断绝大多数情况）。

    GitHub 把标题里的标点**直接删掉**、把空白换成 ``-``，但**不合并**连续的
    ``-``。``## Installation & Quick Start`` → ``installation--quick-start``
    （``&`` 消失留下的两个连字符会保留）。真仓实测：把连续连字符压成一个会把
    合法链接判死（todo-for-ai/docs/FAQ.md 的 ``#installation--quick-start``）。
    """
    text = re.sub(r"<[^>]+>", "", heading)
    text = re.sub(r"!?\[([^\]]*)\]\([^)]*\)", r"\1", text)
    text = re.sub(r"`([^`]*)`", r"\1", text)
    text = text.strip().strip("#").strip()
    text = text.lower()
    keep = []
    for char in text:
        if char.isalnum() or char in "-_":
            keep.append(char)
        elif char in " \t":
            keep.append("-")
        elif unicodedata.category(char).startswith("Z"):
            keep.append("-")
        # 其余标点：GitHub 直接丢掉。
    return "".join(keep).strip("-")


def anchor_forms(heading: str) -> List[str]:
    """同一个标题的几种合法锚点写法，比较时任一命中即算对。

    既有 GitHub 的原始规则，也有「压掉连续连字符」的宽松形式——有些仓库的锚点
    是人手写进链接里的，两种都得认，否则会把读者其实能点到的链接判死。
    """
    slug = github_slug(heading)
    loose = re.sub(r"-{2,}", "-", slug)
    forms = [slug, loose, heading.lower().strip()]
    return [form for form in forms if form]


def headings_of(text: str) -> Dict[str, int]:
    """返回 ``{锚点: 出现次数}``。重复标题在 GitHub 上会带 ``-1`` 后缀，这里
    同时登记基础锚点与序号锚点，避免把合法链接判死。"""
    masked = _mask_code_fences(text)
    seen: Dict[str, int] = {}
    result: Dict[str, int] = {}
    for match in _HEADING_RE.finditer(masked):
        heading = match.group(2).strip().rstrip("#").strip()
        forms = anchor_forms(heading)
        if not forms:
            continue
        slug = forms[0]
        seen[slug] = seen.get(slug, 0) + 1
        for form in forms:
            result[form] = seen[slug]
            if seen[slug] > 1:
                result[f"{form}-{seen[slug] - 1}"] = seen[slug]
    return result


def _normalise_path(raw: str, source_path: str) -> Tuple[str, bool]:
    """把链接里的相对路径归一成仓库根相对路径。

    返回 ``(path, escapes_root)``：向上越出仓库根的目标不再尝试解析，直接
    判 ``escapes_root``。``None`` 表示这是纯锚点（指向当前文件）。
    """
    raw = unquote(raw.strip())
    if raw in {"", ".", "./"}:
        return source_path, False
    base = source_path.split("/")[:-1]
    parts: List[str] = []
    escapes = False
    for piece in raw.split("/"):
        if piece in {"", "."}:
            continue
        if piece == "..":
            if base:
                base.pop()
            elif parts:
                parts.pop()
            else:
                escapes = True
            continue
        parts.append(piece)
    if raw.startswith("/"):
        # 站内绝对路径（/docs/x.md）在 GitHub 上指向仓库根。
        return "/".join(parts), False
    return "/".join(base + parts), escapes


def _split_target(raw: str) -> Tuple[str, Optional[str], bool]:
    """拆成 ``(路径, 锚点, 是否目录)``；``#anchor`` 是纯锚点。"""
    raw = raw.strip()
    # Markdown 允许 ```(target "title")```，标题部分不参与解析。
    match = re.match(r'([^"\s]*)\s+"([^"]*)"', raw)
    if match:
        raw = match.group(1)
    if raw.startswith("#"):
        return "", raw[1:], False
    anchor = None
    if "#" in raw:
        raw, anchor = raw.split("#", 1)
    is_dir = raw.endswith("/") and raw.rstrip("/") not in {"", ".", ".."}
    return raw, (unquote(anchor) if anchor else None), is_dir


def scan_markdown_links(
    text: str,
    *,
    source_path: str = "README.md",
    exists: Optional[Callable[[str], bool]] = None,
    read: Optional[Callable[[str], Optional[str]]] = None,
) -> List[ScannedLink]:
    """扫描一段 Markdown，返回每条链接及其静态判定。

    ``exists`` / ``read`` 由调用方注入（本地仓库给文件系统，远端给 GitHub
    contents API）。两者都是 ``None`` 时只做解析、不做判定（``resolves``
    留在 ``None``）。
    """
    masked = _mask_code_fences(text)
    lines = masked.splitlines()
    # 行内代码在提取前抹掉，位置保持不变。
    clean_lines = [_strip_inline_code(line) for line in lines]
    clean_text = "\n".join(clean_lines)

    refs: Dict[str, str] = {}
    for match in _REF_DEF_RE.finditer(clean_text):
        label = match.group(1).strip().lower()
        refs[label] = (match.group(2) or match.group(3) or "").strip()

    raw_links: List[Tuple[int, str, bool]] = []  # (行号, 原始目标, 是否图片)
    for match in _INLINE_LINK_RE.finditer(clean_text):
        line_no = clean_text.count("\n", 0, match.start()) + 1
        raw_links.append((line_no, match.group(2), bool(match.group(1))))
    for match in _REF_USE_RE.finditer(clean_text):  # [text][label]
        label = (match.group(1) or "").strip().lower()
        if label not in refs:
            continue
        line_no = clean_text.count("\n", 0, match.start()) + 1
        raw_links.append((line_no, refs[label], match.group(0).startswith("!")))

    headings_cache: Dict[str, Dict[str, int]] = {source_path: headings_of(text)}
    results: List[ScannedLink] = []
    for line_no, raw_target, is_image in raw_links:
        raw_target = raw_target.strip()
        if not raw_target:
            continue
        if _HTTP_RE.match(raw_target) or raw_target.startswith(("mailto:", "//")):
            results.append(
                ScannedLink(
                    text=raw_target,
                    target=LinkTarget(raw_target, None),
                    line=line_no,
                    kind="external",
                    is_local=False,
                    is_image=is_image,
                    reason="external link; not checked offline",
                )
            )
            continue
        path_part, anchor, is_dir = _split_target(raw_target)
        if not path_part:
            # 纯锚点：指向当前文件里的标题。``exists`` 只是用来确认当前文件
            # 自己确实存在（调用方把它当「仓库根可查」的开关），不能拿来当
            # 判定：``exists("README.md")`` 在只认识个别路径的夹具里是 False。
            anchors = headings_cache[source_path]
            resolved = bool(anchor) and anchor in anchors
            results.append(
                ScannedLink(
                    text=raw_target,
                    target=LinkTarget(source_path, anchor),
                    line=line_no,
                    kind="anchor",
                    is_local=True,
                    is_image=is_image,
                    resolves=resolved if exists is not None else None,
                    reason="" if resolved else f"no heading matching #{anchor} in {source_path}",
                )
            )
            continue
        path, escapes = _normalise_path(path_part, source_path)
        if escapes:
            results.append(
                ScannedLink(
                    text=raw_target,
                    target=LinkTarget(path_part, anchor),
                    line=line_no,
                    kind="directory" if is_dir else "file",
                    is_local=True,
                    is_image=is_image,
                    resolves=False,
                    escapes_root=True,
                    reason="target escapes the repository root; never followed",
                )
            )
            continue
        kind = "directory" if is_dir else "file"
        if exists is None:
            resolved: Optional[bool] = None
        elif is_dir:
            resolved = exists(path) or exists(f"{path.rstrip('/')}/README.md")
        else:
            resolved = exists(path)
        if exists is not None and not is_dir and anchor and resolved:
            # 文件在就算断链的一半过关；锚点对不上仍然是死链——读者点进去
            # 落在文件顶部而不是他想看的那一节。
            kind = "anchor"
            other = headings_cache.get(path)
            if other is None:
                text_of_other = read(path) if read else None
                if text_of_other is None:
                    # 读不到就不判：不知道有没有那个标题，别乱判死。
                    other = {anchor: 1}
                else:
                    other = headings_of(text_of_other)
                headings_cache[path] = other
            resolved = anchor in other
        reason = ""
        if exists is not None and not resolved:
            if kind == "anchor" and anchor and not escapes:
                reason = f"no heading matching #{anchor} in {path}"
            elif is_dir:
                reason = f"directory {path} does not exist in the repository"
            else:
                reason = f"file {path} does not exist in the repository"
        results.append(
            ScannedLink(
                text=raw_target,
                target=LinkTarget(path, anchor),
                line=line_no,
                kind=kind,
                is_local=True,
                is_image=is_image,
                resolves=resolved,
                reason=reason,
            )
        )
    return results


def find_dead_links(
    text: str,
    *,
    source_path: str = "README.md",
    exists: Optional[Callable[[str], bool]] = None,
    read: Optional[Callable[[str], Optional[str]]] = None,
) -> List[Dict[str, Any]]:
    """只返回**断掉的本地链接**，每条都能照着复核。

    ``exists``/``read`` 缺省时不做判定，返回空列表——不猜。
    """
    if exists is None:
        return []
    dead: List[Dict[str, Any]] = []
    for link in scan_markdown_links(text, source_path=source_path, exists=exists, read=read):
        if not link.is_local or link.resolves is not False:
            continue
        # ``target`` 是给人看、能直接贴进 GitHub 搜索框的形式：纯锚点写
        # ``#heading``，跨文件锚点写 ``路径#heading``，纯路径就写路径。
        if link.kind == "anchor" and link.target.anchor:
            target = (
                f"#{link.target.anchor}"
                if link.text.strip().startswith("#")
                else f"{link.target.path}#{link.target.anchor}"
            )
        else:
            target = link.target.path
        dead.append(
            {
                "source": source_path,
                "line": link.line,
                "target": target,
                "path": link.target.path,
                "anchor": link.target.anchor,
                "kind": link.kind,
                "reason": link.reason,
                "escapes_root": link.escapes_root,
                "text": link.text,
            }
        )
    return dead


def is_markdown_path(path: str) -> bool:
    """路径是否真的是 Markdown 文档（按扩展名判，不按文件名前缀猜）。"""
    return path.lower().endswith((".md", ".markdown", ".mdx"))


def _is_root_readme(path: str) -> bool:
    """仓库根目录下的 README 变体（``README.md`` / ``Readme.rst`` 不算）。"""
    if "/" in path:
        return False
    stem = path.lower()
    return stem.startswith("readme.") and is_markdown_path(path)


def repo_file_exists(owner: str, repo: str, path: str, *, client: Any = None, branch: Optional[str] = None) -> bool:
    """仓库里是否存在某个路径（文件或目录）。

    只用 Git Trees API 的一次调用，不做逐条 HTTP 探测——README 里几十条相对
    链接，一条一个请求会直接把 GitHub 的速率配额烧掉。trees 拿不到（私有仓、
    超大仓被截断、网络抖动）时**一律返回 False**，由调用方把整轮判定降级成
    「查不了」，而不是把每条链接都判死。
    """
    if client is None:
        from .github_client import GitHubClient

        client = GitHubClient()
    target = path.strip().strip("/")
    if not target:
        return False
    try:
        info = client.get_repository(owner, repo)
        if not isinstance(info, dict) or info.get("status_code"):
            return False
        branch = branch or info.get("default_branch") or "main"
        url = f"{GITHUB_API_BASE_URL}/repos/{owner}/{repo}/git/trees/{branch}?recursive=1"
        tree = client._make_request("GET", url)
        if not isinstance(tree, dict) or tree.get("truncated") or "tree" not in tree:
            return False
        paths = {str(node.get("path", "")) for node in tree.get("tree") or []}
    except Exception:
        return False
    if target in paths:
        return True
    prefix = target + "/"
    return any(item.startswith(prefix) for item in paths)


def scan_github_repo(
    owner: str,
    repo: str,
    *,
    client: Any = None,
    branch: Optional[str] = None,
    paths: Optional[List[str]] = None,
    limit: int = 40,
) -> Dict[str, Any]:
    """把某个仓库里的 Markdown 文档扫一遍，给出可复核的死链清单。

    ``paths`` 缺省时自动挑：README.* 与 docs/**/*.md（最多 ``limit`` 个）。
    返回结构里的 ``checked`` 是实际判定过的文件数——调用方拿它判断这一轮到底
    有没有跑起来，别把「一个文件都没读到」当成「没有死链」。
    """
    if client is None:
        from .github_client import GitHubClient

        client = GitHubClient()
    info = client.get_repository(owner, repo)
    if not isinstance(info, dict) or info.get("status_code"):
        return {
            "owner": owner,
            "repo": repo,
            "checked": 0,
            "dead": [],
            "error": "repository not readable",
        }
    branch = branch or info.get("default_branch") or "main"
    tree = client._make_request(
        "GET", f"{GITHUB_API_BASE_URL}/repos/{owner}/{repo}/git/trees/{branch}?recursive=1"
    )
    if not isinstance(tree, dict) or tree.get("truncated") or "tree" not in tree:
        # 拿不到完整文件清单：不猜，直接说查不了。
        return {
            "owner": owner,
            "repo": repo,
            "branch": branch,
            "checked": 0,
            "dead": [],
            "error": "repository tree unavailable or truncated",
        }
    all_paths = [str(node.get("path", "")) for node in tree.get("tree") or [] if node.get("type") == "blob"]
    known = set(all_paths)
    if paths is None:
        # 只认真正的 Markdown：``README.assets/x.png`` 这种以 ``readme.`` 开头的
        # 资源目录会把 PNG 二进制当成文档扫，扫出一堆垃圾「链接」（真仓实测）。
        # 限制在 README 与 docs/ 下是刻意的：这两个位置的链接才是读者真的会点
        # 的，也是维护者认账的那种改动；散落在业务目录里的 Markdown 链接改起来
        # 争议大得多。
        candidates = [p for p in all_paths if is_markdown_path(p) and _is_root_readme(p)]
        seen = set(candidates)
        for path in all_paths:
            if path in seen or not is_markdown_path(path) or not path.startswith("docs/"):
                continue
            seen.add(path)
            candidates.append(path)
        paths = candidates[: max(1, limit)]

    cache: Dict[str, Optional[str]] = {}

    def _read(path: str) -> Optional[str]:
        if path not in cache:
            cache[path] = client.get_file_content(owner, repo, path)
        return cache[path]

    def _exists(path: str) -> bool:
        target = path.strip("/")
        if target in known:
            return True
        return any(p.startswith(target + "/") for p in known)

    dead: List[Dict[str, Any]] = []
    checked = 0
    unreadable: List[str] = []
    for path in paths:
        text = _read(path)
        if not isinstance(text, str):
            unreadable.append(path)
            continue
        checked += 1
        for item in find_dead_links(text, source_path=path, exists=_exists, read=_read):
            dead.append({**item, "repo": f"{owner}/{repo}"})
    return {
        "owner": owner,
        "repo": repo,
        "branch": branch,
        "checked": checked,
        "unreadable": unreadable,
        "dead": dead,
    }
