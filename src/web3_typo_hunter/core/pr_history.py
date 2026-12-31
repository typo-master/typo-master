#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""把已创建的 PR 追加到账本，并据本机 autopilot 记录生成历史说明。

滚动状态文件每轮都会整份覆盖，不能当作历史。这里只转写磁盘上已经有的
仓库、路径、错词和 pull request 地址，不向 GitHub 补查。
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional

PULL_URL = re.compile(r"https://github\.com/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+/pull/\d+")
_LOG_STAMP = re.compile(r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}")
_TYPO_COMMIT = re.compile(r"Fix typo: (?P<typo>[A-Za-z]+) → \S+ in (?P<path>[^\s]+)")
_SECRET = re.compile(r"(?:ghp_|gho_|ghs_|github_pat_|sk-)[A-Za-z0-9_\-]+")


def project_root() -> Path:
    """仓库根目录。本文件位于 src/web3_typo_hunter/core/。"""
    return Path(__file__).resolve().parents[3]


def discover_root() -> Path:
    """读取历史时使用的项目根。测试可以换成临时目录。"""
    return project_root()


LEDGER_PATH = project_root() / "data" / "autopilot_pr_history.jsonl"
DOC_PATH = project_root() / "docs" / "saved-pr-history.md"


def remember_created_pull_requests(result: Optional[Dict[str, Any]]) -> None:
    """把成功创建的 PR 按地址追加进账本。已有地址不覆盖、不删除。"""
    appended = _append_rows(_created_rows(result))
    if appended:
        publish_saved_pr_history()


def remember_rejected_repo(repo: Optional[str], reason: str) -> None:
    """记下维护者明确拒绝过的仓库，避免下一轮对同一仓库重新 fork。

    只记录仓库名和拒绝原因，不记录文件内容或凭据。同一仓库已有记录时不重复写。
    """
    if not isinstance(repo, str) or "/" not in repo:
        return
    if not isinstance(reason, str) or not reason.strip():
        return
    path = Path(LEDGER_PATH)
    for row in _read_jsonl(path):
        if row.get("kind") == "rejected" and row.get("repo") == repo:
            return
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(
            {"kind": "rejected", "repo": repo, "reason": reason.strip()},
            ensure_ascii=False,
        ) + "\n")


def rejected_repos() -> Dict[str, str]:
    """账本里被维护者拒绝过的仓库及其原因。"""
    found: Dict[str, str] = {}
    for row in _read_jsonl(Path(LEDGER_PATH)):
        if row.get("kind") != "rejected":
            continue
        repo = row.get("repo")
        reason = row.get("reason")
        if isinstance(repo, str) and "/" in repo and isinstance(reason, str) and reason.strip():
            found.setdefault(repo, reason.strip())
    return found


def publish_saved_pr_history(doc_path: Optional[Path] = None) -> str:
    """写出简体中文历史说明，并返回同一份文本。"""
    text = render_saved_pr_history()
    target = Path(doc_path) if doc_path is not None else DOC_PATH
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8")
    return text


def render_saved_pr_history(root: Optional[Path] = None) -> str:
    """只根据本机记录生成说明。没有 pull request 地址时直接写明。"""
    root = root or discover_root()
    saved = collect_saved_pull_requests(root)
    summaries = collect_state_summaries(root)
    log_hits = _log_pull_records(root)
    lines: List[str] = ["# 已保存的历史 PR", ""]
    if saved:
        lines.append("之前发过的 PR 有没有保存：有保存。下面只列出本机 autopilot 记录里真实出现的地址。")
        lines.append("")
        lines.append("## 已保存的 pull request")
        for item in saved:
            lines.append(f"- 仓库: {_missing(item.get('repo'))}")
            lines.append(f"  路径: {_missing(item.get('path'))}")
            lines.append(f"  错词: {_missing(item.get('typo'))}")
            lines.append(f"  PR 地址: {item['pr_url']}")
            lines.append(f"  来源: {item['source']}")
    else:
        lines.append("之前发过的 PR 有没有保存：没有保存到 PR 地址。")
    lines.append("")
    lines.append("下面只转写本机 autopilot 记录里已经有的字段。")
    lines.append("")
    lines.append("## 本机 autopilot 记录")
    if not summaries:
        lines.append("- 没有找到 autopilot 状态文件。")
    for summary in summaries:
        lines.append(f"### {summary['source']}")
        if summary.get("run_present"):
            lines.append(f"- run: {_literal(summary.get('run'))}")
        lines.append(f"- prs_created: {_literal(summary.get('prs_created'))}")
        lines.append(f"- success: {_literal(summary.get('success'))}")
        lines.append(f"- dry_run: {_literal(summary.get('dry_run'))}")
        lines.append(f"- error: {_literal(summary.get('error'))}")
        attempts = summary.get("attempts") or []
        if not attempts:
            lines.append("- attempt: 记录里没有")
        for attempt in attempts:
            pr_url = attempt.get("pr_url")
            pr_shown = pr_url if pr_url else "null，没有保存到 PR 地址"
            lines.append(
                "- attempt: "
                f"kind={_literal(attempt.get('kind'))}, "
                f"repo={_literal(attempt.get('repo'))}, "
                f"pr_created={_literal(attempt.get('pr_created'))}, "
                f"pr_url={pr_shown}, "
                f"path={_optional_field(attempt, 'path')}, "
                f"typo={_optional_field(attempt, 'typo')}, "
                f"reason={_literal(attempt.get('reason'))}"
            )
        if not any(item.get("pr_url") for item in attempts):
            lines.append(f"- {summary['source']} 没有保存到 PR 地址。")
    lines.append("")
    if log_hits:
        lines.append("## 日志里出现的 pull request 地址")
        for item in log_hits:
            lines.append(f"- 仓库: {_missing(item.get('repo'))}")
            lines.append(f"  路径: {_missing(item.get('path'))}")
            lines.append(f"  错词: {_missing(item.get('typo'))}")
            lines.append(f"  PR 地址: {item['pr_url']}")
            lines.append(f"  来源: {item['source']}")
    elif _log_sources(root):
        lines.append("autopilot 日志里没有保存到 PR 地址。")
    text = "\n".join(lines).rstrip() + "\n"
    return _SECRET.sub("[redacted]", text)


def collect_saved_pull_requests(root: Optional[Path] = None) -> List[Dict[str, Any]]:
    """账本、状态文件和日志里真实出现过的 pull request，按首次出现去重。"""
    root = root or discover_root()
    found: List[Dict[str, Any]] = []
    seen = set()

    def add(repo: Any, path: Any, typo: Any, url: Any, source: str) -> None:
        if not isinstance(url, str) or not PULL_URL.fullmatch(url.strip()):
            return
        cleaned = url.strip()
        if cleaned in seen:
            return
        seen.add(cleaned)
        found.append({
            "repo": repo if isinstance(repo, str) and repo else None,
            "path": path if isinstance(path, str) and path else None,
            "typo": typo if isinstance(typo, str) and typo else None,
            "pr_url": cleaned,
            "source": source,
        })

    ledger_paths = []
    ledger_paths.append(Path(LEDGER_PATH))
    root_ledger = root / "data" / "autopilot_pr_history.jsonl"
    if _path_key(root_ledger) != _path_key(Path(LEDGER_PATH)):
        ledger_paths.append(root_ledger)
    for ledger in ledger_paths:
        source = _relative(ledger, root) or "data/autopilot_pr_history.jsonl"
        for row in _read_jsonl(ledger):
            add(row.get("repo"), row.get("path"), row.get("typo"), row.get("pr_url"), source)
    for summary in collect_state_summaries(root):
        for attempt in summary.get("attempts") or []:
            add(
                attempt.get("repo"),
                attempt.get("path") if attempt.get("path_present") else None,
                attempt.get("typo") if attempt.get("typo_present") else None,
                attempt.get("pr_url"),
                summary["source"],
            )
    for item in _log_pull_records(root):
        add(item.get("repo"), item.get("path"), item.get("typo"), item.get("pr_url"), item["source"])
    return found


def collect_state_summaries(root: Optional[Path] = None) -> List[Dict[str, Any]]:
    """读取 data 下的 autopilot JSON。只保留结构化字段。"""
    root = root or discover_root()
    data_dir = root / "data"
    if not data_dir.is_dir():
        return []
    summaries = []
    paths = sorted(path for path in data_dir.rglob("*autopilot*.json") if path.is_file())
    for path in paths:
        payload = _read_json(path)
        summary = _summarize_autopilot_json(payload, _relative(path, root))
        if summary is not None:
            summaries.append(summary)
    return summaries


def _created_rows(result: Optional[Dict[str, Any]]) -> List[Dict[str, Any]]:
    if not isinstance(result, dict):
        return []
    rows: List[Dict[str, Any]] = []
    if result.get("pr_created") and result.get("pr_url"):
        rows.append(result)
    for item in result.get("attempts") or []:
        if isinstance(item, dict) and item.get("pr_created") and item.get("pr_url"):
            rows.append(item)
    return rows


def _append_rows(rows: Iterable[Dict[str, Any]]) -> bool:
    existing = set()
    for row in _read_jsonl(Path(LEDGER_PATH)):
        url = row.get("pr_url")
        if isinstance(url, str):
            existing.add(url.strip())
    fresh = []
    for row in rows:
        url = row.get("pr_url")
        if not isinstance(url, str) or not PULL_URL.fullmatch(url.strip()):
            continue
        cleaned = url.strip()
        if cleaned in existing:
            continue
        existing.add(cleaned)
        fresh.append({
            "repo": row.get("repo"),
            "path": row.get("path"),
            "typo": row.get("typo"),
            "pr_url": cleaned,
        })
    if not fresh:
        return False
    path = Path(LEDGER_PATH)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        for item in fresh:
            handle.write(json.dumps(item, ensure_ascii=False) + "\n")
    return True


def _summarize_autopilot_json(payload: Any, source: str) -> Optional[Dict[str, Any]]:
    if not isinstance(payload, dict):
        return None
    result = payload.get("result") if isinstance(payload.get("result"), dict) else payload
    if not isinstance(result, dict):
        return None
    if "attempts" not in result and "prs_created" not in result:
        return None
    attempts = []
    for item in result.get("attempts") or []:
        if not isinstance(item, dict):
            continue
        pr_url = item.get("pr_url")
        if not isinstance(pr_url, str) or not PULL_URL.fullmatch(pr_url.strip()):
            pr_url = None
        else:
            pr_url = pr_url.strip()
        attempts.append({
            "kind": item.get("kind"),
            "repo": item.get("repo"),
            "pr_created": item.get("pr_created"),
            "pr_url": pr_url,
            "path": item.get("path"),
            "path_present": "path" in item and isinstance(item.get("path"), str) and bool(item.get("path")),
            "typo": item.get("typo"),
            "typo_present": "typo" in item and isinstance(item.get("typo"), str) and bool(item.get("typo")),
            "reason": item.get("reason") if "reason" in item else item.get("error"),
        })
    return {
        "source": source,
        "run": payload.get("run"),
        "run_present": "run" in payload,
        "prs_created": result.get("prs_created"),
        "success": result.get("success"),
        "dry_run": result.get("dry_run"),
        "error": result.get("error"),
        "attempts": attempts,
    }


def _log_sources(root: Path) -> List[Path]:
    patterns = (
        (root / "src" / "results", "web3_typo_hunter_*.log"),
        (root / ".pm2" / "logs", "typomaster-autopilot*.log"),
    )
    found = []
    for directory, pattern in patterns:
        if directory.is_dir():
            found.extend(path for path in sorted(directory.glob(pattern)) if path.is_file())
    return found


def _log_pull_records(root: Path) -> List[Dict[str, Any]]:
    """日志只抽取 pull request 地址。同一文件里只有一条地址和一条错词时才带上路径。"""
    found = []
    seen = set()
    for path in _log_sources(root):
        try:
            text = path.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        if _log_is_unit_fixture(text):
            continue
        urls = []
        typos = []
        for line in text.splitlines():
            urls.extend(PULL_URL.findall(line))
            match = _TYPO_COMMIT.search(line)
            if match:
                typos.append((match.group("typo"), match.group("path").rstrip(".,")))
        unique_typos = list(dict.fromkeys(typos))
        paired = unique_typos[0] if len(set(urls)) == 1 and len(unique_typos) == 1 else (None, None)
        source = _relative(path, root)
        for url in urls:
            if url in seen or _pull_url_is_unit_fixture(url):
                continue
            seen.add(url)
            typo, file_path = paired
            found.append({
                "repo": _repo_from_pull_url(url),
                "path": file_path,
                "typo": typo,
                "pr_url": url,
                "source": source,
            })
    return found


def _log_is_unit_fixture(text: str) -> bool:
    """同一秒写完的日志是单测夹具，不是一次真实的克隆和提 PR。"""
    stamps = _LOG_STAMP.findall(text)
    return len(stamps) >= 2 and len(set(stamps)) == 1


def _pull_url_is_unit_fixture(url: str) -> bool:
    """upstream/repo、me/repo 这类占位仓库只出现在单测里。"""
    parts = url.split("/")
    if len(parts) < 5:
        return False
    owner, repo = parts[3], parts[4]
    return owner in {"upstream", "me"} and repo == "repo"


def _read_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None


def _read_jsonl(path: Path) -> List[Dict[str, Any]]:
    if not path.is_file():
        return []
    rows = []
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


def _repo_from_pull_url(url: str) -> Optional[str]:
    match = PULL_URL.fullmatch(url)
    if not match:
        return None
    parts = url.split("/")
    if len(parts) < 5:
        return None
    return f"{parts[3]}/{parts[4]}"


def _relative(path: Path, root: Path) -> str:
    try:
        return path.resolve().relative_to(root.resolve()).as_posix()
    except ValueError:
        return path.as_posix()


def _path_key(path: Path) -> str:
    try:
        return str(path.resolve())
    except OSError:
        return str(path)


def _literal(value: Any) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, str):
        return _SECRET.sub("[redacted]", value)
    if isinstance(value, (int, float)):
        return json.dumps(value)
    return _SECRET.sub("[redacted]", json.dumps(value, ensure_ascii=False))


def _missing(value: Any) -> str:
    if isinstance(value, str) and value:
        return _SECRET.sub("[redacted]", value)
    return "记录里没有"


def _optional_field(attempt: Dict[str, Any], key: str) -> str:
    if attempt.get(f"{key}_present"):
        return _literal(attempt.get(key))
    return "记录里没有"
