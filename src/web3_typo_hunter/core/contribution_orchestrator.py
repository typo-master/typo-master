#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
core.contribution_orchestrator — 蹭 PR 机会的统一协调器

把三种蹭点（typo / 翻译 / issue 修复）统一接到 core 底座上，
让每种蹭点都能端到端走通：选仓 → 准备工作区(fork) → 改文件 → 提 PR。

旧实现的痛点：translator/issue_finder 止步于"生成内容"，没有 fork→push→建PR 的衔接；
本协调器复用 PRSubmitter + RepoWorkspaceManager，消除"最后一公里"缺失。
"""

from __future__ import annotations

import asyncio
import os
import time
from dataclasses import dataclass
from typing import Any, Dict, List, Optional

from ..utils.logger import logger
from .github_client import GitHubClient, resolve_github_token
from .pr_history import remember_created_pull_requests
from .repo_blocklist import blocked_reason
from .pr_quality import (
    check_candidate,
    check_file_diff,
    meets_bundle_threshold,
    rank_typo_candidates,
)
from .repo_progress import record_progress
from .pr_memory import (
    backfill_from_history,
    daily_budget_exhausted,
    refresh_pr_states,
    refresh_rejection_reasons,
    remember_pr,
    remember_rejection,
    rejected_repos,
    should_skip_repo,
    template_heavy_repos,
)
from .pr_submitter import PRSubmitter, PRSubmission
from .pr_writer import PRContentWriter
from .repo_scorer import RepoScorer
from .repo_workspace import RepoWorkspaceManager, Workspace

_RATE_MARKERS = ("rate limit", "secondary rate", "abuse detection")
_AUTH_MARKERS = ("bad credentials", "requires authentication", "unauthorized", "invalid token")
_PERM_MARKERS = ("permission", "resource not accessible", "forbidden", "must have", "not accessible")


def _repo_level_duplicate(hit: Dict[str, Any]) -> bool:
    """查重命中是否意味着“整个仓库都该放弃”（而不是只跳过某个文件）。

    “与已有 pull request 重复”只覆盖单个文件，仓库里别的文件仍可能可提。
    """
    return hit.get("reason") not in {None, "", "与已有 pull request 重复"}


def classify_github_failure(payload: Any) -> Optional[str]:
    """把 GitHub 错误体分成 authentication、permission 或 rate limit。

    正常搜索结果（带 items）返回 None。
    """
    if not isinstance(payload, dict):
        return None
    if isinstance(payload.get("items"), list):
        return None
    message = str(payload.get("message") or "")
    low = message.lower()
    status = payload.get("status_code")
    try:
        status_i = int(status) if status is not None else None
    except (TypeError, ValueError):
        status_i = None
    if status_i == 429 or any(marker in low for marker in _RATE_MARKERS):
        return "rate limit"
    if status_i == 401 or any(marker in low for marker in _AUTH_MARKERS):
        return "authentication"
    if status_i == 403 or any(marker in low for marker in _PERM_MARKERS):
        return "permission"
    return None


def _search_failure(payload: Any, *, fallback: str) -> Optional[str]:
    """搜索结果没有 items 时给出失败原因。空的 items 列表不是失败。"""
    if isinstance(payload, dict) and isinstance(payload.get("items"), list):
        return None
    classified = classify_github_failure(payload)
    if classified:
        return classified
    if isinstance(payload, dict) and payload.get("message"):
        return str(payload.get("message"))
    return fallback


def _code_search_failure(payload: Any) -> Optional[str]:
    """代码搜索没有 items 时给出失败原因。空的 items 列表不是失败。"""
    return _search_failure(payload, fallback="code search failed")


def _pull_number(pr: Dict[str, Any]) -> Optional[int]:
    """列表条目里的 PR 编号。真实响应在 number，也可能只出现在 url。"""
    number = pr.get("number")
    if isinstance(number, int) and not isinstance(number, bool):
        return number
    for key in ("url", "html_url"):
        value = pr.get(key)
        if not isinstance(value, str):
            continue
        import re
        match = re.search(r"/pulls?/(\d+)(?:\D|$)", value)
        if match:
            return int(match.group(1))
    return None


def open_pr_duplicates_typo(
    pr: Any,
    path: str,
    typo: str,
    file_records: Optional[List[Any]] = None,
) -> bool:
    """开放 PR 是否已经改到同一文件，并且标题、正文或 patch 含同一个错词。

    ``file_records`` 来自该 PR 的文件查询，不用列表接口上的 ``changed_files`` 计数。
    已关闭或已合并的不算。文件名必须与目标路径整段相等。
    """
    import re

    if not isinstance(pr, dict) or not isinstance(path, str) or not path:
        return False
    if not isinstance(typo, str) or not typo:
        return False
    if pr.get("merged_at"):
        return False
    state = str(pr.get("state") or "open").strip().lower()
    if state != "open":
        return False
    patches: List[str] = []
    for item in file_records or []:
        if isinstance(item, str):
            filename, patch = item, ""
        elif isinstance(item, dict):
            filename = item.get("filename") or item.get("path") or ""
            patch = item.get("patch") if isinstance(item.get("patch"), str) else ""
        else:
            continue
        if isinstance(filename, str) and filename == path:
            patches.append(patch)
    if not patches:
        return False
    title = pr.get("title") if isinstance(pr.get("title"), str) else ""
    body = pr.get("body") if isinstance(pr.get("body"), str) else ""
    explicit = pr.get("typo")
    if isinstance(explicit, str) and explicit.lower() == typo.lower():
        return True
    text = "\n".join([title, body, *patches])
    return re.search(rf"\b{re.escape(typo)}\b", text, re.IGNORECASE) is not None


@dataclass
class TypoFixResult:
    """typo 蹭 PR 的中间结果。"""

    repo_info: Dict[str, Any]
    changed_files: List[str]
    fixes_detail: str


class ContributionOrchestrator:
    """统一的蹭 PR 协调器，复用 core 底座。"""

    def __init__(
        self,
        github_client: Optional[GitHubClient] = None,
        workspace_manager: Optional[RepoWorkspaceManager] = None,
        pr_submitter: Optional[PRSubmitter] = None,
    ):
        self.github = github_client or GitHubClient(token=resolve_github_token())
        self.workspace = workspace_manager or RepoWorkspaceManager(self.github)
        self.prs = pr_submitter or PRSubmitter(self.github, self.workspace)
        self.scorer = RepoScorer(self.github)
        # 一轮里的闸门结果：提了多少候选、多少过闸、多少被挡、为什么被挡。
        # 只在 run_autopilot 里重置；实例是单线程顺序使用的（run_forever 同步循环），
        # 并发跑同一个实例会串味，届时需要改成每次运行传入独立的统计对象。
        self._gate_stats: Dict[str, Any] = self._empty_gate_stats()

    @staticmethod
    def _empty_gate_stats() -> Dict[str, Any]:
        return {"passed": 0, "blocked": 0, "codes": {}, "changed_lines": 0}

    def _record_gate(self, verdict: Any, *, changed_lines: int = 0) -> None:
        """记一次 ``check_candidate`` 的结果。

        汇报只报 ``prs_created`` 时，"挡掉了 12 个垃圾候选"和"根本没找到候选"
        看起来一样，无法判断该收紧还是扩词。这里把过闸/被挡/code 分布记下来。
        """
        stats = self._gate_stats
        if getattr(verdict, "ok", False):
            stats["passed"] += 1
            stats["changed_lines"] += max(0, int(changed_lines or 0))
            return
        stats["blocked"] += 1
        code = str(getattr(verdict, "code", "") or "unknown")
        stats["codes"][code] = stats["codes"].get(code, 0) + 1

    # ------------------------------------------------------------------ #
    # Typo 蹭 PR（端到端）
    # ------------------------------------------------------------------ #
    def contribute_typo_pr(
        self,
        owner: str,
        repo: str,
        create_pr: bool = True,
        branch_name: Optional[str] = None,
        llm_client: Any = None,
    ) -> Dict[str, Any]:
        """对目标仓库扫描 typo → 修复 → 提 PR。"""
        from ..scanner.typo_scanner import TypoScanner
        from ..scanner.typo_fixer import TypoFixer

        # 用户屏蔽的仓库：分析阶段（clone 之前）就拒绝。
        block = blocked_reason(f"{owner}/{repo}")
        if block:
            logger.info("跳过被屏蔽的仓库: %s/%s (%s)", owner, repo, block)
            return {"success": False, "typos_found": 0, "pr_created": False,
                    "reason": block, "blocked": True, "repo": f"{owner}/{repo}"}

        # 1. 准备工作区（自动 fork 外部仓库）
        ws = self.workspace.prepare(
            owner, repo, branch_name=branch_name or f"fix/typos-{int(time.time())}"
        )

        # 2. 扫描
        scanner = TypoScanner()
        repo_info = scanner.scan_repo({"local_path": ws.local_path})
        repo_info = scanner.confirm_typos(repo_info)

        if repo_info.get("confirmed_typos_count", 0) == 0:
            self.workspace.cleanup(ws)
            record_progress(f"{owner}/{repo}", "typo", "analyzed", note="no typos found")
            return {"success": True, "typos_found": 0, "pr_created": False, "reason": "no typos"}

        # 3. 修复
        fixer = TypoFixer()
        repo_info = fixer.fix_typos(repo_info)

        if not repo_info.get("fixed_files"):
            self.workspace.cleanup(ws)
            record_progress(f"{owner}/{repo}", "typo", "attempted",
                            note="no safe fixes", findings=repo_info["confirmed_typos_count"])
            return {"success": True, "typos_found": repo_info["confirmed_typos_count"], "pr_created": False, "reason": "no safe fixes"}

        fixes_detail = fixer.generate_fix_report(repo_info)

        if not create_pr:
            self.workspace.cleanup(ws)
            return {
                "success": True,
                "typos_found": repo_info["confirmed_typos_count"],
                "pr_created": False,
                "changed_files": repo_info["fixed_files"],
                "workspace": ws.local_path,
            }

        # 4. 提 PR：标题和正文按仓库语言实时生成，LLM 不可用时退回对应语言模板。
        content = PRContentWriter(self.github, llm_client).generate(
            owner=owner,
            repo=repo,
            path=repo_info["fixed_files"][0] if repo_info["fixed_files"] else "",
            kind="typo_batch",
            files=repo_info["fixed_files"],
            details=fixes_detail,
        )
        submission = self.prs.submit(
            ws,
            repo_info["fixed_files"],
            content.title,
            content.body,
            commit_message=content.title,
        )
        if submission.success:
            record_progress(f"{owner}/{repo}", "typo", "pr_open",
                            findings=repo_info["confirmed_typos_count"],
                            pr_url=submission.pr_url)
        else:
            record_progress(f"{owner}/{repo}", "typo", "attempted",
                            note=str(submission.message or "submit failed"),
                            findings=repo_info["confirmed_typos_count"])
        return self._format_result(submission, extra={
            "typos_found": repo_info["confirmed_typos_count"],
            "changed_files": repo_info["fixed_files"],
            "pr_language": content.language,
            "pr_content_source": content.generated_by,
            "pr_title": content.title,
            "pr_body": content.body,
        })

    # ------------------------------------------------------------------ #
    # 翻译 README 蹭 PR（端到端）
    # ------------------------------------------------------------------ #
    def contribute_translation_pr(
        self,
        owner: str,
        repo: str,
        target_lang: str = "zh",
        create_pr: bool = True,
        branch_name: Optional[str] = None,
        llm_client: Any = None,
    ) -> Dict[str, Any]:
        """翻译目标仓库 README → 提 PR。"""
        from ..translator.document_translator import DocumentTranslator

        readme = self.github.get_readme(owner, repo)
        if not readme:
            return {"success": False, "error": "README not found"}

        translator = DocumentTranslator(llm_client=llm_client)
        result = asyncio.run(self._translate(translator, readme, target_lang))
        if not result.get("success"):
            return {"success": False, "error": result.get("error", "translation failed")}

        target_filename = result.get("target_filename", f"README.{target_lang}.md")
        translated_content = result["translated_content"]

        ws = self.workspace.prepare(owner, repo, branch_name=branch_name or f"docs/add-{target_lang}-readme")
        self.workspace.write_file(ws, target_filename, translated_content)

        if not create_pr:
            self.workspace.cleanup(ws)
            return {"success": True, "pr_created": False, "target_file": target_filename, "workspace": ws.local_path}

        content = PRContentWriter(self.github, llm_client).generate(
            owner=owner,
            repo=repo,
            path=target_filename,
            kind="translation",
            target_lang=target_lang,
        )
        submission = self.prs.submit(
            ws, [target_filename], content.title, content.body, commit_message=content.title
        )
        return self._format_result(submission, extra={
            "target_file": target_filename,
            "pr_language": content.language,
            "pr_content_source": content.generated_by,
            "pr_title": content.title,
            "pr_body": content.body,
        })

    async def _translate(self, translator, readme, target_lang):
        """run translate_repo_readme 的核心翻译（绕过其旧 github_api 依赖）。"""
        from ..translator.language_detector import LanguageDetector
        detector = LanguageDetector()
        source_lang = detector.detect(readme)
        if source_lang == target_lang:
            return {"success": False, "error": f"Source language is already {target_lang}"}
        result = await translator.translate(readme, source_lang, target_lang)
        if result.get("success"):
            result["target_filename"] = translator._get_target_filename("README.md", target_lang)
        return result

    # ------------------------------------------------------------------ #
    # Issue 修复蹭 PR（端到端骨架）
    # ------------------------------------------------------------------ #
    def discover_issues(
        self,
        owner: str,
        repo: str,
        labels: Optional[List[str]] = None,
        limit: int = 30,
    ) -> List[Dict[str, Any]]:
        """发现目标仓库的 good-first-issue 等可蹭 issue（不提 PR）。"""
        from ..issue_finder.issue_analyzer import IssueAnalyzer, IssueInfo

        analyzer = IssueAnalyzer(github_api=self._legacy_api_adapter(), llm_client=None)
        raw_issues = self.github.get_issues(owner, repo, state="open", per_page=limit)
        if labels:
            label_set = {l.lower() for l in labels}
            raw_issues = [i for i in raw_issues if label_set & {lbl["name"].lower() for lbl in i.get("labels", [])}]

        results = []
        for raw in raw_issues:
            try:
                issue = analyzer._parse_issue(raw)
                analysis = asyncio.run(analyzer.analyze_issue(issue))
                results.append(analysis)
            except Exception as e:
                logger.debug(f"分析 issue {raw.get('number')} 出错: {e}")
        results.sort(key=lambda x: x.get("score", 0), reverse=True)
        return results

    def contribute_issue_fix_pr(
        self,
        owner: str,
        repo: str,
        issue_number: int,
        fix_files: Dict[str, str],
        fix_summary: str,
        issue_title: str = "",
        branch_name: Optional[str] = None,
        llm_client: Any = None,
        issue_body: str = "",
    ) -> Dict[str, Any]:
        """对指定 issue 提交修复 PR。

        Args:
            fix_files: {相对路径: 文件内容} 由调用方（或上游 LLM）生成的修复内容
        """
        ws = self.workspace.prepare(owner, repo, branch_name=branch_name or f"fix/issue-{issue_number}")
        for rel_path, content in fix_files.items():
            self.workspace.write_file(ws, rel_path, content)

        content = PRContentWriter(self.github, llm_client).generate(
            owner=owner,
            repo=repo,
            path=next(iter(fix_files), ""),
            kind="issue_fix",
            issue={"number": issue_number, "title": issue_title, "body": issue_body},
            files=list(fix_files.keys()),
            details=fix_summary,
        )
        submission = self.prs.submit(
            ws, list(fix_files.keys()), content.title, content.body, commit_message=content.title
        )
        return self._format_result(submission, extra={
            "issue_number": issue_number,
            "pr_language": content.language,
            "pr_content_source": content.generated_by,
            "pr_title": content.title,
            "pr_body": content.body,
        })

    # ------------------------------------------------------------------ #
    # 选仓（按易蹭度）
    # ------------------------------------------------------------------ #
    def find_opportunities(
        self,
        repos: List[Dict[str, Any]],
        top_n: int = 10,
    ) -> List[Dict[str, Any]]:
        """对一批仓库评分排序，返回易蹭度最高的 top_n。"""
        scored = []
        for r in repos:
            full = r.get("full_name", "")
            if "/" not in full:
                continue
            # 用户屏蔽的仓库：连评分（分析）都不做。
            if blocked_reason(full):
                logger.info("跳过被屏蔽的仓库（评分阶段）: %s", full)
                continue
            owner, repo = full.split("/", 1)
            try:
                cf = self.scorer.score(owner, repo, repo_info=r)
                scored.append({**r, **cf.as_dict()})
            except Exception as e:
                logger.debug(f"评分 {full} 出错: {e}")
        return RepoScorer.rank(scored)[:top_n]

    # ------------------------------------------------------------------ #
    # 无人值守闭环：搜索 → 评分 → 扫描修复 →（可选）提 PR
    # ------------------------------------------------------------------ #
    def run_autopilot(
        self,
        *,
        days: int = 30,
        min_stars: int = 50,
        search_limit: int = 10,
        max_prs: int = 1,
        create_pr: bool = True,
        min_score: float = 0.0,
        topics: Optional[List[str]] = None,
        query: Optional[str] = None,
        languages: Optional[List[str]] = None,
        kinds: Optional[List[str]] = None,
        llm_client: Any = None,
    ) -> Dict[str, Any]:
        """一条命令跑完整蹭 PR 循环。

        默认 ``create_pr=True``：找到可安全修复的 typo 或文档 bug 就 fork 并提 PR，受
        ``max_prs`` 限制，并跳过本账号已经开过 PR 的仓库，也跳过别人已经对同一文件
        提出同一错词的开放 PR。传 ``create_pr=False``
        只审核。``kinds`` 默认 ``["typo", "issue"]``。typo 用代码搜索定位明确错词。
        issue 只修正文写明坏链接和真实文件名、且 README 里确实有这条链接的文档 bug。

        Returns:
            结构化结果：候选仓库、每次尝试、实际创建的 PR 数。
        """
        from ..discovery.repo_finder import RepoFinder

        # 每轮重置闸门统计：这轮的结果不该被上一轮的数字污染。
        self._gate_stats = self._empty_gate_stats()

        # 每轮开始前回查本账号过去 PR 的状态：merged/closed 写回记忆，
        # 被关闭的仓库自动进入冷却，下一轮选仓时跳过。
        if create_pr:
            # 先把旧账本/日志里出现过、但没进记忆的 PR 补成 created 行：
            # 否则 refresh_pr_states 永远查不到它们的合并结果，价值指标也缺分母。
            try:
                backfilled = backfill_from_history()
                if backfilled.get("backfilled"):
                    logger.info(
                        "PR 记忆回填：新增 %s 条 created 记录（跳过 %s 条）",
                        backfilled.get("backfilled"), backfilled.get("skipped"),
                    )
            except Exception as exc:  # noqa: BLE001 - 回填失败不阻断本轮
                logger.warning(f"PR 记忆回填失败: {exc}")
            try:
                refresh = refresh_pr_states(self.github)
                if refresh.get("updated"):
                    logger.info(
                        "PR 状态回查：检查 %s 个仓库，更新 %s 条记录",
                        refresh.get("checked"), refresh.get("updated"),
                    )
            except Exception as exc:  # noqa: BLE001 - 回查失败不阻断本轮
                logger.warning(f"PR 状态回查失败: {exc}")
            # 读被关闭 PR 的维护者评论：把真实拒绝理由记进记忆库，供后续避坑。
            try:
                learned = refresh_rejection_reasons(self.github)
                if learned.get("updated"):
                    logger.info("拒绝理由回查：更新 %s 条", learned.get("updated"))
            except Exception as exc:  # noqa: BLE001
                logger.warning(f"拒绝理由回查失败: {exc}")

        search_limit = max(1, int(search_limit))
        max_prs = max(0, int(max_prs))
        # 每日预算：已达当天上限就只允许干跑，不再实际提交。
        if create_pr and daily_budget_exhausted():
            logger.info("今日 PR 数量已达上限，本轮改为干跑")
            create_pr = False
        selected_kinds = [
            k for k in (kinds or ["typo", "issue", "bug", "security"])
            if k in {"typo", "issue", "translation", "bug", "security"}
        ]
        attempts: List[Dict[str, Any]] = []
        prs_created = 0
        issue_error: Optional[str] = None
        typo_error: Optional[str] = None
        # typo 与 bug 审查都是全局搜索，不依赖候选仓库评分。评分每个仓库要打十几次
        # API，放前面会把这两步拖在限流后面，所以先做。bug 审查排在 typo 前面：
        # 每轮只有 1 个 PR 名额，先做 typo 会把 bug 审查饿死。
        if "issue" in selected_kinds and not (create_pr and prs_created >= max_prs):
            try:
                result = self.review_bug_issues(create_pr=create_pr, limit=search_limit, llm_client=llm_client)
            except Exception as exc:
                logger.warning(f"autopilot bug 审查失败: {exc}")
                result = {"success": False, "error": str(exc)}
            attempts.append({"repo": result.get("repo"), "kind": "issue", **result})
            if result.get("pr_created"):
                prs_created += 1
            if result.get("success") is False:
                issue_error = str(result.get("reason") or result.get("error") or "issue search failed")

        # bug / security：只在有可自动修复规则时跑，与 typo 共用同一套门禁。
        for finding_kind in ("bug", "security"):
            if finding_kind not in selected_kinds or (create_pr and prs_created >= max_prs):
                continue
            try:
                result = self.contribute_code_findings(
                    finding_kind, create_pr=create_pr, limit=search_limit,
                    min_stars=min_stars, llm_client=llm_client,
                )
            except Exception as exc:
                logger.warning(f"autopilot {finding_kind} 搜索失败: {exc}")
                result = {"success": False, "pr_created": False,
                          "reason": classify_github_failure({"message": str(exc)})}
            attempts.append({"repo": result.get("repo"), "kind": finding_kind, **result})
            if result.get("pr_created"):
                prs_created += 1

        if "typo" in selected_kinds and not (create_pr and prs_created >= max_prs):
            try:
                result = self.contribute_known_typos(
                    create_pr=create_pr,
                    limit=search_limit,
                    min_stars=min_stars,
                    llm_client=llm_client,
                )
            except Exception as exc:
                logger.warning(f"autopilot typo 搜索失败: {exc}")
                result = {
                    "success": False,
                    "pr_created": False,
                    "reason": classify_github_failure({"message": str(exc)}) or "code search failed",
                    "error": str(exc),
                }
            # 两条发现路径都没给出结论时（自有仓扫描无候选、全球搜索也没命中过阈值），
            # 仍然报一条诚实的「没有可提交的候选」，而不是让它变成 None。
            if result is None:
                result = {
                    "success": True,
                    "pr_created": False,
                    "reason": "no in-threshold typo",
                }
            attempts.append({"repo": result.get("repo"), "kind": "typo", **result})
            if result.get("pr_created"):
                prs_created += 1
            if result.get("success") is False:
                typo_error = str(
                    result.get("reason")
                    or result.get("error")
                    or result.get("message")
                    or "code search failed"
                )

        # 翻译仍按仓库评分挑目标。本轮 PR 额度用完就不再打分。
        needs_repos = "translation" in selected_kinds and not (create_pr and prs_created >= max_prs)
        repos: List[Dict[str, Any]] = []
        ranked: List[Dict[str, Any]] = []
        eligible: List[Dict[str, Any]] = []
        if needs_repos:
            repos = RepoFinder(self.github.token).search_repos(
                days=days,
                min_stars=min_stars,
                limit=search_limit,
                topics=topics,
                query=query,
                languages=languages,
            )
            ranked = self.find_opportunities(repos, top_n=search_limit)
            eligible = [
                r for r in ranked
                if float(r.get("contribution_friendliness_score") or 0) >= min_score
            ]

        for candidate in eligible:
            if create_pr and prs_created >= max_prs:
                break
            full = candidate.get("full_name", "")
            if "/" not in full:
                continue
            owner, repo = full.split("/", 1)
            skip_reason = should_skip_repo(full, create_pr=create_pr)
            if skip_reason:
                logger.info("跳过 %s：%s", full, skip_reason)
                continue
            if create_pr and self._already_has_open_pr(owner, repo):
                attempts.append({
                    "repo": full,
                    "skipped": True,
                    "reason": "open pull request already exists from this account",
                })
                continue
            for kind in selected_kinds:
                if kind in {"typo", "issue"}:
                    continue
                if create_pr and prs_created >= max_prs:
                    break
                try:
                    result = self._attempt_kind(
                        kind, owner, repo, create_pr=create_pr, llm_client=llm_client
                    )
                except Exception as exc:
                    logger.warning(f"autopilot 处理 {full} ({kind}) 失败: {exc}")
                    attempts.append({"repo": full, "kind": kind, "success": False, "error": str(exc)})
                    continue
                attempts.append({"repo": full, "kind": kind, **result})
                if result.get("pr_created"):
                    prs_created += 1

        errors = [part for part in (issue_error, typo_error) if part]
        outcome = {
            "success": not errors,
            "dry_run": not create_pr,
            "kinds": selected_kinds,
            # 候选数是「所有分支一共试着处理的仓库数」，不只是翻译分支评分出来的
            # ranked：只算 ranked 会让 typo/bug/issue 的产出显示成 candidates=0，
            # 看起来像「一个都没找到」。
            "candidates": len({a.get("repo") for a in attempts if a.get("repo")}),
            "eligible": len(eligible),
            "attempted": len(attempts),
            "prs_created": prs_created,
            "max_prs": max_prs,
            # 过程指标：过闸 / 被挡 / 被挡原因 / 通过候选的预计体量。
            # 只报 prs_created 时「挡掉了多少垃圾」和「压根没找到」无法区分。
            "gates": dict(self._gate_stats),
            "error": "; ".join(errors) if errors else None,
            "attempts": attempts,
        }
        remember_created_pull_requests(outcome)
        return outcome

    def _attempt_kind(
        self,
        kind: str,
        owner: str,
        repo: str,
        *,
        create_pr: bool,
        llm_client: Any = None,
    ) -> Dict[str, Any]:
        """对一个仓库跑一种蹭点。issue 只挑一个 good first issue。"""
        if kind == "translation":
            return self.contribute_translation_pr(owner, repo, create_pr=create_pr, llm_client=llm_client)
        return {"success": False, "pr_created": False, "reason": f"unsupported kind {kind}"}

    # 已知错词 → 正确拼写（确定性替换，非 LLM）。选词三条硬标准：
    #   1) 正确拼写唯一，存在任何合法同形词/人名/包名的一律不收；
    #   2) 仅按词边界匹配，大小写变体走 _match_typo_case；
    #   3) 只作用于文档扩展名（见 _collect_repo_typo_fixes 的 doc_exts）。
    # 干跑实测（2026-12-30）36 词里有 10 个词的首批命中是项目名/资源文件名
    # （``mircode/calender`` 仓名、``mona-lisa-suprise.gif`` 图片名、
    # ``occurence_element`` 代码标识符），所以计数时要排除链接目标与裸路径
    # （见 ``_count_typos_in_files`` / ``_path_like_token``）。
    # 顺序不影响行为（候选按价值排序，不再按词序取第一个命中）。
    KNOWN_TYPOS = (
        ("recieve", "receive"),
        ("recieved", "received"),
        ("seperate", "separate"),
        ("occured", "occurred"),
        ("definately", "definitely"),
        ("untill", "until"),
        ("adress", "address"),
        ("begining", "beginning"),
        ("calender", "calendar"),
        ("comming", "coming"),
        ("completly", "completely"),
        ("dependant", "dependent"),
        ("enviroment", "environment"),
        ("existance", "existence"),
        ("existant", "existent"),
        ("experiance", "experience"),
        ("foward", "forward"),
        ("guarentee", "guarantee"),
        ("hierachy", "hierarchy"),
        ("immediatly", "immediately"),
        ("interupt", "interrupt"),
        ("langauge", "language"),
        ("occurence", "occurrence"),
        ("ommit", "omit"),
        ("priviledge", "privilege"),
        ("recomend", "recommend"),
        ("refered", "referred"),
        ("refering", "referring"),
        ("seperated", "separated"),
        ("similiar", "similar"),
        ("succesful", "successful"),
        ("supercede", "supersede"),
        ("suprise", "surprise"),
        ("tommorow", "tomorrow"),
        ("usefull", "useful"),
        ("wierd", "weird"),
    )

    # 文档扩展名：typo 只改这些文件，代码文件一律不碰（避免改坏标识符）。
    TYPO_DOC_EXTS = frozenset({".md", ".txt", ".rst", ".adoc", ".html", ".yml", ".yaml"})

    # ------------------------------------------------------------------ #
    # Bug / 安全漏洞蹭 PR（代码搜索 → 单文件机械修复 → 提 PR）
    # ------------------------------------------------------------------ #
    def contribute_code_findings(
        self,
        kind: str,
        *,
        create_pr: bool = True,
        limit: int = 5,
        min_stars: int = 50,
        llm_client: Any = None,
    ) -> Dict[str, Any]:
        """对明确可修的代码缺陷（目前是 ``bug`` 维度的 bare except）提 PR。

        只用 ``auto_fixable`` 规则走自动修复；``security`` 维度的报告类问题
        （eval/硬编码密钥等）不自动改，交由人工，避免把猜测写进别人的代码。

        与 typo 一样，先过屏蔽 / 记忆 / 进度门禁，再对命中的单文件做行内
        替换，最后复用 ``_submit_single_file_fix`` 提 PR。一个仓库只提一个。
        """
        from .code_findings import RULES_BY_ID, fix_content, search_queries, scan_content

        if kind not in {"bug", "security"}:
            return {"success": False, "pr_created": False, "reason": f"unsupported kind {kind}"}
        queries = search_queries(kind)
        if not queries:
            # 该维度没有可自动修复的规则：只报告能力，不自动提 PR。
            return {
                "success": True, "pr_created": False,
                "reason": f"no auto-fixable {kind} rules; report-only",
                "kind": kind,
            }

        threshold = max(0, int(min_stars))
        declined = rejected_repos()
        rejection_seen: Optional[Dict[str, Any]] = None
        for query in queries:
            try:
                found = self.github.search_code(query, per_page=max(1, limit))
            except Exception as exc:
                reason = classify_github_failure({"message": str(exc)}) or "code search failed"
                return {"success": False, "pr_created": False, "reason": reason, "error": str(exc)}
            failure = _code_search_failure(found)
            if failure:
                return {"success": False, "pr_created": False, "reason": failure, "error": failure}
            for item in found.get("items") or []:
                repo_info = item.get("repository") or {}
                full = repo_info.get("full_name") or ""
                path = item.get("path") or ""
                if "/" not in full or not path or repo_info.get("fork"):
                    continue
                owner, repo = full.split("/", 1)
                if full in declined:
                    continue
                block = blocked_reason(full)
                if block:
                    logger.info("跳过被屏蔽的仓库: %s (%s)", full, block)
                    continue
                skip_reason = should_skip_repo(full, create_pr=create_pr)
                if skip_reason:
                    logger.info("跳过 %s：%s", full, skip_reason)
                    continue
                stars = self._stars_for_typo_target(repo_info, owner, repo)
                if isinstance(stars, str):
                    return {"success": False, "pr_created": False, "reason": stars, "error": stars}
                if stars is None or stars < threshold:
                    continue

                content = self.github.get_file_content(owner, repo, path)
                if not content:
                    continue
                findings = scan_content(content, kind)
                if not findings:
                    continue
                # 选一条可自动修复的命中来做替换。
                fixable = next((f for f in findings if f.get("auto_fixable")), None)
                if fixable is None:
                    record_progress(full, kind, "analyzed",
                                    note="report-only findings, no auto fix",
                                    findings=len(findings))
                    continue
                if not create_pr:
                    return {
                        "success": True, "pr_created": False, "repo": full, "path": path,
                        "rule": fixable["rule_id"], "reason": "dry run", "kind": kind,
                    }
                fix = fix_content(content, fixable["rule_id"])
                if not fix:
                    continue
                submitted = self._submit_single_file_fix(
                    owner, repo, path, _apply_inline(content, fix),
                    fix["before"], fix["after"],
                    llm_client=llm_client,
                    context=_finding_context(content, fixable["line"]),
                    kind="bug",
                    stars=stars,
                )
                submitted["stars"] = stars
                submitted["kind"] = kind
                submitted["rule_id"] = fixable["rule_id"]
                rejection = self._maintainer_rejection(submitted)
                if rejection:
                    remember_rejection(full, rejection, status="blocked")
                    declined[full] = rejection
                    submitted["reason"] = submitted.get("reason") or rejection
                    submitted["error"] = submitted["reason"]
                    rejection_seen = submitted
                    continue
                if submitted.get("pr_created") and submitted.get("pr_url"):
                    remember_created_pull_requests(submitted)
                    self._remember_created_pr(full, submitted)
                    record_progress(full, kind, "pr_open", findings=len(findings),
                                    pr_url=submitted.get("pr_url"))
                elif submitted.get("success"):
                    record_progress(full, kind, "attempted",
                                    note=str(submitted.get("reason") or "no change"),
                                    findings=len(findings))
                return submitted
        if rejection_seen is not None:
            return rejection_seen
        return {"success": True, "pr_created": False, "reason": f"no in-threshold {kind} finding"}

    def contribute_known_typos(
        self,
        *,
        create_pr: bool = True,
        limit: int = 5,
        min_stars: int = 50,
        llm_client: Any = None,
        also_owned: bool = True,
    ) -> Dict[str, Any]:
        """用代码搜索定位文档里的明确错词，挑**价值最高**的一个仓库提 PR。

        与旧「逐错词全球搜索、命中即提」的关键区别：先把候选仓按价值排序
        （星标 × 可达处数 × 查重干净度），再从排在前面、且凑够聚合处数的
        仓库里提。原因是 2026-10 那批 60 个 PR：搜索顺序决定提哪个仓，
        先命中的多半是小仓单处改动，正是合并率 23.3% 的来源。

        一个仓库只提一个 PR。候选仓的内容每个错词枚举一次（仓内搜索只记
        文件路径不取内容），确定处数后才纳入排序、才做查重与内容读取。

        ``also_owned=True`` 时优先走 :meth:`contribute_owned_typos`（在自己的
        可写仓里直接扫描），只有那边没给出候选才回退到全球搜索。原因见
        :mod:`owned_repo_scan`：全球搜索的命中绝大多数是陌生仓，而陌生仓现在
        一律被闸门拒绝（``foreign_repo``），只走搜索这条路产出会恒为 0。
        """
        if also_owned:
            owned = self.contribute_owned_typos(
                create_pr=create_pr, limit=limit, min_stars=min_stars, llm_client=llm_client,
            )
            if owned is not None:
                return owned
        return self._search_typo_candidates(
            create_pr=create_pr, limit=limit, min_stars=min_stars, llm_client=llm_client,
        )

    def _search_typo_candidates(
        self,
        *,
        create_pr: bool = True,
        limit: int = 5,
        min_stars: int = 50,
        llm_client: Any = None,
    ) -> Optional[Dict[str, Any]]:
        """全球代码搜索路径（旧实现原样保留，作为自有仓扫描的兜底）。

        返回 ``None`` 表示「这条路径没找到能提交的候选，交给调用方换一条路」；
        返回 dict 表示已经有结论（成功、干跑、被查重、凑不够阈值等）。
        """
        import re

        threshold = max(0, int(min_stars))
        declined = rejected_repos()
        # 维护者拒绝只跳过该仓库。本轮没有提交成功时，把拒绝原因带回，
        # 不能让后面某个错词的「没有命中」把这次拒绝盖成成功。
        rejection_seen: Optional[Dict[str, Any]] = None
        # 找到却被自己筛掉的最后一个候选：返回它，账本里才看得见
        # 「试过 bpocallaghan 但只凑到 2 处」而不是一条 repo=null 的空记录。
        skipped_seen: Optional[Dict[str, Any]] = None
        min_items = self._min_typos_per_pr()

        # 1. 候选仓：每个错词一次全球搜索，只取不 fork、星标够、没被屏蔽的仓。
        #    只记“命中文件路径”，处数在第 2 步按文件内容一次数清——
        #    按错词逐个仓内搜索会把 code search 配额烧光（36 词 × N 仓）。
        repos: Dict[str, Dict[str, Any]] = {}
        for wrong, _right in self.KNOWN_TYPOS:
            try:
                found = self.github.search_code(
                    f"{wrong} in:file extension:md", per_page=max(1, limit)
                )
            except Exception as exc:
                logger.warning(f"代码搜索 {wrong} 失败: {exc}")
                reason = classify_github_failure({"message": str(exc)}) or "code search failed"
                return {"success": False, "pr_created": False, "reason": reason, "error": str(exc)}
            failure = _code_search_failure(found)
            if failure:
                logger.warning(f"代码搜索 {wrong} 失败: {failure}")
                return {
                    "success": False,
                    "pr_created": False,
                    "reason": failure,
                    "error": failure,
                }
            for item in found.get("items") or []:
                repo_info = item.get("repository") or {}
                full = repo_info.get("full_name") or ""
                path = item.get("path") or ""
                if "/" not in full or not path or repo_info.get("fork"):
                    continue
                owner, repo = full.split("/", 1)
                entry = repos.get(full)
                if entry is None:
                    if full in declined:
                        continue
                    # 用户屏蔽：分析阶段就跳过（不查星标、不查 PR、不 fork）。
                    block = blocked_reason(full)
                    if block:
                        logger.info("跳过被屏蔽的仓库: %s (%s)", full, block)
                        continue
                    # PR 记忆库统一拦截：永久拉黑 / 拒绝冷却 / 近期提交冷却。
                    skip_reason = should_skip_repo(full, create_pr=create_pr)
                    if skip_reason:
                        logger.info("跳过 %s：%s", full, skip_reason)
                        continue
                    stars = self._stars_for_typo_target(repo_info, owner, repo)
                    if isinstance(stars, str):
                        return {"success": False, "pr_created": False, "reason": stars, "error": stars}
                    if stars is None or stars < threshold:
                        continue
                    entry = {"repo": full, "owner": owner, "repo_name": repo,
                             "stars": stars, "paths": set()}
                    repos[full] = entry
                entry["paths"].add(path)

        # 2. 读每个命中文件、一次数清所有已知错词，筛掉凑不够阈值的仓。
        #    仓级战绩只读一次账本，传给每个仓的排序（别在循环里一仓读一遍整本账）。
        try:
            from . import pr_memory as _pr_memory

            repo_outcomes = _pr_memory.outcome_by_repo()
        except Exception as exc:  # pragma: no cover - 账本损坏不影响排序
            logger.debug("读取仓级战绩失败，按无战绩排序: %s", exc)
            repo_outcomes = {}
        candidates: List[Dict[str, Any]] = []
        below_threshold: List[Dict[str, Any]] = []
        for entry in repos.values():
            files, files_error = self._count_typos_in_files(
                entry["owner"], entry["repo_name"], sorted(entry["paths"])
            )
            if files_error:
                # 个别文件读不到（>1MB 的 README、被删的分支）不该连累整仓：
                # 记一条 debug，只要还有文件可计数就继续。
                logger.debug("统计 %s 处数时跳过 %s", entry["repo"], "; ".join(files_error))
                if not files:
                    continue
            estimated = sum(sum(counts.values()) for counts in files.values())
            if not estimated:
                continue
            if not meets_bundle_threshold(estimated, entry["stars"], min_items):
                # 凑不够阈值也要带回账本：界面里才看得见「试过这个仓、只差几处」。
                below_threshold.append({**entry, "files": files, "estimated_typos": estimated})
                continue
            entry["files"] = files
            entry["estimated_typos"] = estimated
            # 估算已过阈值，先按已知项排序；查重干净的文件会让分数再升一点。
            entry.update(rank_typo_candidates([entry], outcomes=repo_outcomes)[0])
            candidates.append(entry)

        if not candidates:
            if below_threshold:
                best = max(below_threshold, key=lambda c: (c["estimated_typos"], c["stars"], c["repo"]))
                first_path = next(iter(best["files"]))
                record_progress(best["repo"], "typo", "analyzed",
                                note="below typo bundle threshold",
                                findings=best["estimated_typos"])
                return {
                    "success": True,
                    "pr_created": False,
                    "repo": best["repo"],
                    "path": first_path,
                    "typo": next(iter(best["files"][first_path])),
                    "stars": best["stars"],
                    "reason": (
                        f"only {best['estimated_typos']} typo fix(es) found; "
                        f"a PR should bundle at least {min_items}"
                    ),
                    "typos_fixed": best["estimated_typos"],
                    "files_changed": len(best["files"]),
                    "value_score": rank_typo_candidates([best], outcomes={})[0]["value_score"],
                    "value_grade": rank_typo_candidates([best], outcomes={})[0]["value_grade"],
                }
            return {"success": True, "pr_created": False, "reason": "no in-threshold typo"}

        # 3. 候选已定：交给共用的提交收尾（查重 → 聚合 → 闸门 → 提交）。
        #    自有仓扫描路径走的是同一段收尾，所以两边的防重复与闸门口径必然一致。
        return self._submit_typo_candidates(
            candidates, create_pr=create_pr, llm_client=llm_client,
        )

    def _workable_writable_repos(
        self, *, limit: int, min_stars: int, create_pr: bool,
    ) -> List[str]:
        """按价值挑出「这轮值得扫」的可写仓（已过用户屏蔽与 PR 记忆拦截）。

        先取全量可写清单（按近期活跃排序），再按战绩/星标重排；``min_stars`` 只用来
        砍掉明显无人问津的仓（0 星的自己仓不能一刀切掉：目录仓、实验仓也常被读）。
        """
        from . import contributable_repos

        # 先解析一次清单（有缓存时零成本）：``ranked_writable_repos`` 排序用的是
        # 「最近一次清单」，没解析过就只会拿到空列表。
        contributable_repos.list_writable_repos(self.github)
        # 多扫一些再筛：清单前段的仓可能全部被屏蔽或冷却挡掉。
        wanted = max(4, int(limit) * 3)
        names = contributable_repos.ranked_writable_repos(limit=wanted)
        picked: List[str] = []
        for name in names:
            full = str(name or "")
            if "/" not in full:
                continue
            block = blocked_reason(full)
            if block:
                logger.info("跳过被屏蔽的仓库: %s (%s)", full, block)
                continue
            skip_reason = should_skip_repo(full, create_pr=create_pr)
            if skip_reason:
                logger.info("跳过 %s：%s", full, skip_reason)
                continue
            stars = (contributable_repos.writable_repo_stars() or {}).get(full.lower())
            if min_stars and stars and stars < min_stars:
                continue
            picked.append(full)
            if len(picked) >= max(1, int(limit)):
                break
        return picked

    def contribute_owned_typos(
        self,
        *,
        create_pr: bool = True,
        limit: int = 5,
        min_stars: int = 50,
        llm_client: Any = None,
    ) -> Optional[Dict[str, Any]]:
        """在自己的可写仓里扫描错词（:mod:`owned_repo_scan`），有候选就提交。

        为什么需要这条路径：全球代码搜索的命中绝大多数是陌生仓，而陌生仓一律被
        闸门拒绝，于是「发现侧越努力、产出越恒等于 0」。改为先在自己能写的仓里找，
        候选天然可提交。

        返回 ``None`` 表示这条路径没有产出（清单拿不到 / 扫描无命中 / 都不够阈值），
        由调用方回退全球搜索；返回 dict 表示已有结论。
        """
        from .contributable_repos import writable_check_disabled
        from .owned_repo_scan import scan_writable_repos

        if writable_check_disabled():
            return None
        repos = self._workable_writable_repos(
            limit=limit, min_stars=min_stars, create_pr=create_pr
        )
        if not repos:
            logger.info("自有仓扫描：没有可扫的可写仓")
            return None

        known = tuple(self.KNOWN_TYPOS)
        scans = scan_writable_repos(
            repos, known_typos=known, client=self.github,
            max_repos=max(1, int(limit)), filters_for=self._typo_count_filters,
        )
        hits = [scan for scan in scans if scan.estimated_typos]
        if not hits:
            for scan in scans:
                if scan.error:
                    logger.debug("自有仓扫描 %s：%s", scan.repo, scan.error)
            return None

        candidates = [scan.as_candidate() for scan in hits]
        candidates = rank_typo_candidates(candidates)
        candidates.sort(key=lambda c: (-c["value_score"], c["repo"]))

        submitted = self._submit_typo_candidates(
            candidates, create_pr=create_pr, llm_client=llm_client
        )
        if submitted is None:
            return None
        submitted.setdefault("discovery", "owned_repo_scan")
        submitted["scanned_repos"] = len(repos)
        if submitted.get("repo") and not submitted.get("pr_created"):
            record_progress(
                str(submitted["repo"]), "typo",
                "attempted" if submitted.get("success") else "analyzed",
                note=str(submitted.get("reason") or "")[:200],
            )
        return submitted

    def _typo_count_filters(self, text: str) -> "tuple[Any, Any]":
        """给 ``owned_repo_scan`` 的计数回调：与替换阶段同一套过滤口径。

        围栏区间在这里只算一遍（每个文件一次），而不是每命中一处重算一次。
        """
        fences = self._fenced_ranges(text)
        return (
            lambda body, pos: self._pos_in_ranges(fences, pos),
            self._typo_hit_is_path_like,
        )

    def _submit_typo_candidates(
        self,
        candidates: List[Dict[str, Any]],
        *,
        create_pr: bool,
        llm_client: Any = None,
    ) -> Optional[Dict[str, Any]]:
        """共用的提交收尾：按价值排序 → 查重 → 聚合修复 → 闸门 → 提交一个 PR。

        ``candidates`` 每项需要 ``repo`` / ``owner`` / ``repo_name`` / ``stars`` /
        ``files``（``{路径: {错词: 处数}}``）/ ``estimated_typos`` 与排序分
        （``rank_score`` 或 ``value_score``）。

        返回 ``None`` 表示「一个候选都没提交成功」（调用方可换一条发现路径）；
        返回 dict 表示有明确结论（成功 / 干跑 / 被查重 / 凑不够阈值 / 硬错误）。
        """
        declined = rejected_repos()
        min_items = self._min_typos_per_pr()
        import re  # 收尾阶段用词边界复核错词是否真的出现（原实现也在局部 import）
        # 仓级战绩只读一次账本：查重挡掉部分文件后要重算价值分，两处都得用它。
        try:
            from . import pr_memory as _pr_memory

            repo_outcomes = _pr_memory.outcome_by_repo()
        except Exception as exc:  # pragma: no cover - 账本损坏不影响排序
            logger.debug("读取仓级战绩失败，按无战绩排序: %s", exc)
            repo_outcomes = {}
        # 维护者拒绝只跳过该仓库。本轮没有提交成功时，把拒绝原因带回，
        # 不能让后面某个错词的「没有命中」把这次拒绝盖成成功。
        rejection_seen: Optional[Dict[str, Any]] = None
        # 找到却被自己筛掉的最后一个候选：返回它，账本里才看得见
        # 「试过 bpocallaghan 但只凑到 2 处」而不是一条 repo=null 的空记录。
        skipped_seen: Optional[Dict[str, Any]] = None
        duplicate_seen: Optional[Dict[str, Any]] = None
        for candidate in sorted(
            candidates,
            key=lambda c: (-float(c.get("rank_score") or 0.0),
                           -float(c.get("value_score") or 0.0), c["repo"]),
        ):
            owner, repo, full = candidate["owner"], candidate["repo_name"], candidate["repo"]
            stars = candidate["stars"]
            files = candidate["files"]

            # 本账号已对该仓有未关闭 PR：干跑时也跳过，避免把"已经提过"报成候选。
            if not create_pr and self._already_has_open_pr(owner, repo):
                duplicate_seen = {"success": True, "pr_created": False, "repo": full,
                                  "reason": "open pull request already exists from this account",
                                  "stars": stars}
                continue

            # 查重：开放 PR 列表每仓只拉一次；再按 (文件, 错词) 核对 patch。
            pulls: List[Dict[str, Any]] = []
            if create_pr:
                pulls, list_error = self._list_open_pulls(owner, repo)
                if list_error:
                    return {"success": False, "pr_created": False, "reason": list_error,
                            "error": list_error, "repo": full, "stars": stars}
                if self._login_owns_any(pulls):
                    duplicate_seen = {"success": True, "pr_created": False, "repo": full,
                                      "reason": "open pull request already exists from this account",
                                      "stars": stars}
                    continue
            # 已被别人覆盖的 (文件, 错词) 不重复核对：同一个 PR 拉两次文件没有意义。
            checked_pairs: Dict[Any, bool] = {}
            clean_files: Dict[str, List[str]] = {}
            duplicate_hit: Optional[Dict[str, Any]] = None
            for path, wrongs in files.items():
                kept: List[str] = []
                for wrong in wrongs:
                    closed_hit, closed_error = self._closed_pr_covers_typo(owner, repo, path, wrong)
                    if closed_error:
                        return {"success": False, "pr_created": False, "reason": closed_error,
                                "error": closed_error, "repo": full, "path": path,
                                "typo": wrong, "stars": stars}
                    if closed_hit:
                        remember_rejection(full, "maintainer closed an earlier pull request for this typo")
                        declined[full] = "maintainer closed an earlier pull request for this typo"
                        duplicate_hit = {"success": True, "pr_created": False, "repo": full,
                                         "path": path, "typo": wrong, "stars": stars,
                                         "reason": "maintainer closed an earlier pull request for this typo"}
                        break
                    covered = False
                    for existing in pulls:
                        key = (path, wrong, _pull_number(existing))
                        if checked_pairs.get(key):
                            covered = True
                            break
                        hit, file_error = self._open_pr_covers_typo(owner, repo, existing, path, wrong)
                        if file_error:
                            return {"success": False, "pr_created": False, "reason": file_error,
                                    "error": file_error, "repo": full, "path": path,
                                    "typo": wrong, "stars": stars}
                        if hit:
                            checked_pairs[key] = True
                            covered = True
                            break
                    if covered:
                        duplicate_hit = {"success": True, "pr_created": False, "repo": full,
                                         "path": path, "typo": wrong, "stars": stars,
                                         "reason": "与已有 pull request 重复"}
                        continue
                    kept.append(wrong)
                if duplicate_hit and _repo_level_duplicate(duplicate_hit):
                    # 本账号被关过同类 PR：整仓放弃，不再读内容。
                    break
                if kept:
                    clean_files[path] = kept
            if duplicate_hit and _repo_level_duplicate(duplicate_hit):
                duplicate_seen = duplicate_hit
                continue
            if not clean_files:
                if duplicate_hit:
                    duplicate_seen = duplicate_hit
                continue
            # 被查重挡掉的文件不读内容，只用干净文件重算一次价值分。
            entry_view = dict(candidate)
            entry_view["files"] = clean_files
            entry_view["clean_files"] = len(clean_files)
            entry_view["owner_open_pr"] = False
            ranked = rank_typo_candidates([entry_view], outcomes=repo_outcomes)[0]
            # 4. 只读干净文件，收集真实修复清单（每个文件只用它的第一个错词起搜）。
            bundled: List[Dict[str, Any]] = []
            for path, wrongs in clean_files.items():
                content = self.github.get_file_content(owner, repo, path)
                if not content:
                    continue
                fixes = None
                for wrong in wrongs:
                    if not re.search(rf"\b{wrong}\b", content, re.IGNORECASE):
                        continue
                    fixes = self._collect_repo_typo_fixes(
                        owner, repo, path, content, wrong,
                        dict(self.KNOWN_TYPOS).get(wrong, ""),
                        known_files=list(clean_files),
                    )
                    break
                if fixes:
                    bundled.extend(fixes)
            if not bundled:
                continue
            bundled_typos = sum(int(f.get("typos_fixed") or 1) for f in bundled)
            if not meets_bundle_threshold(bundled_typos, stars, min_items):
                logger.info(
                    "跳过 %s：只找到 %s 处可聚合的 typo（至少需 %s）",
                    full, bundled_typos, min_items,
                )
                record_progress(full, "typo", "analyzed",
                                note="below typo bundle threshold",
                                findings=bundled_typos)
                skipped_seen = {
                    "success": True,
                    "pr_created": False,
                    "repo": full,
                    "path": bundled[0].get("path"),
                    "typo": bundled[0].get("wrong"),
                    "stars": stars,
                    "reason": (
                        f"only {bundled_typos} typo fix(es) found; "
                        f"a PR should bundle at least {min_items}"
                    ),
                    "value_score": ranked["value_score"],
                    "value_grade": ranked["value_grade"],
                }
                continue
            if not create_pr:
                return {
                    "success": True,
                    "pr_created": False,
                    "repo": full,
                    "path": bundled[0].get("path"),
                    "typo": bundled[0].get("wrong"),
                    "stars": stars,
                    "reason": "dry run",
                    "value_score": ranked["value_score"],
                    "value_grade": ranked["value_grade"],
                    "typos_fixed": bundled_typos,
                    "files_changed": len(bundled),
                }
            submitted = self.submit_multiple_fixes(
                owner, repo, bundled, llm_client=llm_client, kind="typo_batch", stars=stars
            )
            submitted["stars"] = stars
            # 兼容旧字段：聚合提交后仍暴露首个 typo/path，供历史账本与调用方读取。
            submitted.setdefault("typo", bundled[0].get("wrong"))
            submitted.setdefault("path", bundled[0].get("path"))
            submitted.setdefault("paths", [f.get("path") for f in bundled])
            if submitted.get("success") is False and not submitted.get("reason"):
                raw = str(submitted.get("message") or submitted.get("error") or "")
                submitted["reason"] = raw or "pull request failed"
                submitted["error"] = submitted["reason"]
            rejection = self._maintainer_rejection(submitted)
            if rejection:
                remember_rejection(full, rejection, status="blocked")
                declined[full] = rejection
                submitted["reason"] = submitted.get("reason") or rejection
                submitted["error"] = submitted["reason"]
                rejection_seen = submitted
                continue
            if submitted.get("pr_created") and submitted.get("pr_url"):
                remember_created_pull_requests(submitted)
                self._remember_created_pr(full, submitted)
                record_progress(full, "typo", "pr_open", findings=1,
                                pr_url=submitted.get("pr_url"))
            elif submitted.get("success"):
                record_progress(full, "typo", "attempted",
                                note=str(submitted.get("reason") or "no change"))
            return submitted
        if rejection_seen is not None:
            return rejection_seen
        if duplicate_seen is not None:
            return duplicate_seen
        if skipped_seen is not None:
            return skipped_seen
        # 一个候选都没提交成功：交给调用方决定是换一条发现路径还是收工。
        return None

    def _remember_created_pr(self, repo: str, submitted: Dict[str, Any]) -> None:
        """把新建 PR 写进记忆库，用于冷却与文案质量统计。"""
        try:
            remember_pr(
                repo=repo,
                pr_url=submitted.get("pr_url"),
                kind=str(submitted.get("kind") or "typo"),
                path=submitted.get("path"),
                typo=submitted.get("typo"),
                language=submitted.get("pr_language"),
                content_source=submitted.get("pr_content_source"),
                files_changed=1 if submitted.get("path") else 0,
                title=submitted.get("pr_title"),
                body=submitted.get("pr_body"),
            )
        except Exception as exc:  # noqa: BLE001 - 记账失败不应阻断提 PR
            logger.warning(f"记录 PR 记忆失败 {repo}: {exc}")

    def _stars_for_typo_target(
        self, repo_info: Dict[str, Any], owner: str, repo: str
    ) -> Any:
        """返回已知星标。鉴权、权限或限流失败时返回原因字符串。未知则返回 None。"""
        direct = self._coerce_star_count(repo_info.get("stargazers_count")) if "stargazers_count" in repo_info else None
        if "stargazers_count" in repo_info and direct is not None:
            return direct
        try:
            info = self.github.get_repository(owner, repo)
        except Exception as exc:
            reason = classify_github_failure({"message": str(exc)})
            if reason:
                return reason
            return None
        if not isinstance(info, dict):
            return None
        blocked = classify_github_failure(info)
        if blocked:
            return blocked
        if "stargazers_count" not in info:
            return None
        return self._coerce_star_count(info.get("stargazers_count"))

    @staticmethod
    def _coerce_star_count(value: Any) -> Optional[int]:
        if isinstance(value, bool) or value is None:
            return None
        if isinstance(value, (int, float)):
            return int(value)
        if isinstance(value, str) and value.strip().isdigit():
            return int(value.strip())
        return None

    @staticmethod
    def _typo_context(content: str, typo: str, radius: int = 2) -> Optional[str]:
        """取错词附近几行，给 PR 文案生成器提供上下文。"""
        if not isinstance(content, str) or not isinstance(typo, str) or not typo:
            return None
        lines = content.splitlines()
        needle = typo.lower()
        for index, line in enumerate(lines):
            if needle in line.lower():
                start = max(0, index - radius)
                end = min(len(lines), index + radius + 1)
                snippet = "\n".join(lines[start:end]).strip()
                return snippet[:1200] or None
        return None

    def submit_multiple_fixes(
        self,
        owner: str,
        repo: str,
        fixes: List[Dict[str, Any]],
        *,
        llm_client: Any = None,
        kind: str = "typo_batch",
        stars: Optional[int] = None,
    ) -> Dict[str, Any]:
        """一次 PR 提交同仓库的多个文件修复（聚合是避免“只改一个 typo”垃圾 PR 的关键）。

        ``fixes`` 每项含 ``path`` / ``content``（改后全文）/ ``wrong`` / ``right`` /
        可选 ``context``。任一文件读不到就整体放弃，避免半个改动。
        写 GitHub 前统一过 PR 质量闸门。
        """
        if not fixes:
            return {"success": False, "pr_created": False, "message": "没有改动的文件",
                    "repo": f"{owner}/{repo}"}

        # 读取每个文件并统计真实改动
        prepared: List[Dict[str, Any]] = []
        total_typos = 0
        total_changed = 0
        suspicious: List[str] = []
        for fix in fixes:
            path = fix.get("path", "")
            content = fix.get("content", "")
            if not path or not isinstance(content, str):
                continue
            current = self.github.get_file(owner, repo, path)
            if not current:
                return {"success": False, "pr_created": False,
                        "message": f"无法读取待修复文件: {path}", "repo": f"{owner}/{repo}"}
            before = self.github.get_file_content(owner, repo, path) or ""
            diff = check_file_diff(before, content)
            suspicious.extend(diff["suspicious"])
            total_changed += diff["changed_lines"]
            tf = fix.get("typos_fixed")
            total_typos += int(tf) if isinstance(tf, int) else (len(tf) if tf else 1)
            prepared.append({"path": path, "content": content, "sha": current["sha"],
                             "wrong": fix.get("wrong"), "right": fix.get("right"),
                             "context": fix.get("context")})

        if not prepared:
            return {"success": False, "pr_created": False, "message": "没有可提交的文件",
                    "repo": f"{owner}/{repo}"}

        # 聚合后的 PR 文案（多文件）
        file_paths = [p["path"] for p in prepared]
        content_model = PRContentWriter(self.github, llm_client).generate(
            owner=owner, repo=repo,
            path=prepared[0]["path"],
            kind="typo_batch",
            files=file_paths,
            details=_aggregate_fix_details(prepared),
            wrong=prepared[0]["wrong"], right=prepared[0]["right"],
        )
        title = content_model.title

        # ---- PR 质量闸门（写之前拦；聚合后改多文件，typos 数按实际替换计数） ----
        # repo_gate=True：闸门内部再查一次拉黑/冷却/待评审堆积，堵住任何绕过
        # should_skip_repo 的新调用方（2026-10 的重复提交就是这样漏出去的）。
        verdict = check_candidate(
            kind=kind,
            repo=f"{owner}/{repo}",
            path=prepared[0]["path"],
            typos_fixed=total_typos,
            files_changed=len(prepared),
            changed_lines=total_changed,
            stars=stars,
            title=title,
            repo_gate=True,
            body=content_model.body,
        )
        if suspicious:
            verdict = _append_suspicion(verdict, suspicious)
        self._record_gate(verdict, changed_lines=total_changed)
        if not verdict.ok:
            logger.info("PR 质量闸门拒绝聚合提交 %s/%s: %s", owner, repo, "; ".join(verdict.reasons))
            return {
                "success": False, "pr_created": False,
                "rejected_by_quality_gate": True,
                "reason": "; ".join(verdict.reasons),
                "quality_code": verdict.code,
                "quality_metrics": verdict.metrics,
                "repo": f"{owner}/{repo}",
                "paths": file_paths,
            }

        fork = self.github.create_fork(owner, repo)
        if not fork.success or not fork.fork_owner:
            return {"success": False, "pr_created": False,
                    "message": fork.message or "fork 失败", "repo": f"{owner}/{repo}"}
        base = self.github._get_default_branch(owner, repo)
        head_sha = self.github.get_branch_sha(fork.fork_owner, repo, base)
        if not head_sha:
            return {"success": False, "pr_created": False, "message": "fork 分支不可用",
                    "repo": f"{owner}/{repo}"}
        branch = f"fix/docs-{int(time.time())}"
        if not self.github.create_branch(fork.fork_owner, repo, branch, head_sha):
            return {"success": False, "pr_created": False, "message": "创建分支失败",
                    "repo": f"{owner}/{repo}"}
        for item in prepared:
            written = self.github.put_file(
                fork.fork_owner, repo, item["path"], item["content"], title, item["sha"], branch
            )
            if not written.get("success"):
                return {"success": False, "pr_created": False,
                        "message": written.get("message"), "repo": f"{owner}/{repo}"}
        opened = self.github.create_pull_request(
            upstream_owner=owner, repo=repo, title=title, body=content_model.body,
            head_branch=branch, fork_owner=fork.fork_owner, base=base,
        )
        return {
            "success": bool(opened.get("success")),
            "pr_created": bool(opened.get("success")),
            "pr_url": opened.get("html_url"),
            "pr_number": opened.get("number"),
            "branch": branch,
            "message": opened.get("message"),
            "paths": file_paths,
            "typos_fixed": total_typos,
            "repo": f"{owner}/{repo}",
            "pr_title": title,
            "pr_body": content_model.body,
            "pr_language": content_model.language,
            "pr_content_source": content_model.generated_by,
            # 价值分随候选一起返回：调用方可据此排序，服务端不重复计算。
            "value_score": verdict.metrics.get("value_score"),
            "value_grade": verdict.metrics.get("value_grade"),
            "quality_metrics": verdict.metrics,
        }

    def _submit_single_file_fix(
        self,
        owner: str,
        repo: str,
        path: str,
        content: str,
        wrong: str,
        right: str,
        *,
        llm_client: Any = None,
        context: Optional[str] = None,
        issue: Optional[Dict[str, Any]] = None,
        kind: str = "typo",
        stars: Optional[int] = None,
    ) -> Dict[str, Any]:
        """用 API 提交单个已确认的文档修复，不克隆仓库。

        标题和正文由 PRContentWriter 按仓库语言实时生成；LLM 不可用时使用
        同语言的简洁模板，不会再对英文仓库固定输出中文。

        真正写 GitHub 之前必须通过 PR 质量闸门：改动太小 / 改到标识符或 URL /
        低星仓库 / 文案像模板，一律拒绝提交并返回可读原因。
        """
        content_model = PRContentWriter(self.github, llm_client).generate(
            owner=owner,
            repo=repo,
            path=path,
            kind=kind,
            wrong=wrong,
            right=right,
            context=context,
            issue=issue,
        )
        title = content_model.title
        # ---- PR 质量闸门（写之前拦） ----
        before_content = self.github.get_file_content(owner, repo, path) or ""
        diff = check_file_diff(before_content, content)
        verdict = check_candidate(
            kind=("typo_batch" if kind == "typo_batch" else kind),
            repo=f"{owner}/{repo}",
            path=path,
            typos_fixed=1 if wrong and wrong != right else (1 if diff["changed_lines"] else 0),
            files_changed=1,
            changed_lines=diff["changed_lines"],
            stars=stars,
            title=title,
            body=content_model.body,
            repo_gate=True,
        )
        self._record_gate(verdict, changed_lines=diff["changed_lines"])
        if not verdict.ok:
            logger.info("PR 质量闸门拒绝 %s/%s: %s", owner, repo, "; ".join(verdict.reasons))
            return {
                "success": False, "pr_created": False,
                "rejected_by_quality_gate": True,
                "reason": "; ".join(verdict.reasons),
                "quality_code": verdict.code,
                "quality_metrics": verdict.metrics,
                "repo": f"{owner}/{repo}",
                "path": path,
                "typo": wrong,
            }
        current = self.github.get_file(owner, repo, path)
        if not current:
            return {"success": False, "pr_created": False, "message": "无法读取待修复文件", "repo": f"{owner}/{repo}"}
        fork = self.github.create_fork(owner, repo)
        if not fork.success or not fork.fork_owner:
            return {"success": False, "pr_created": False, "message": fork.message or "fork 失败", "repo": f"{owner}/{repo}"}
        base = self.github._get_default_branch(owner, repo)
        head_sha = self.github.get_branch_sha(fork.fork_owner, repo, base)
        if not head_sha:
            return {"success": False, "pr_created": False, "message": "fork 分支不可用", "repo": f"{owner}/{repo}"}
        branch = f"fix/docs-{int(time.time())}"
        if not self.github.create_branch(fork.fork_owner, repo, branch, head_sha):
            return {"success": False, "pr_created": False, "message": "创建分支失败", "repo": f"{owner}/{repo}"}
        # fork 刚创建时文件 sha 与上游一致。
        written = self.github.put_file(
            fork.fork_owner, repo, path, content, title, current["sha"], branch
        )
        if not written.get("success"):
            return {"success": False, "pr_created": False, "message": written.get("message"), "repo": f"{owner}/{repo}"}
        opened = self.github.create_pull_request(
            upstream_owner=owner,
            repo=repo,
            title=title,
            body=content_model.body,
            head_branch=branch,
            fork_owner=fork.fork_owner,
            base=base,
        )
        return {
            "success": bool(opened.get("success")),
            "pr_created": bool(opened.get("success")),
            "pr_url": opened.get("html_url"),
            "pr_number": opened.get("number"),
            "branch": branch,
            "message": opened.get("message"),
            "path": path,
            "typo": wrong,
            "repo": f"{owner}/{repo}",
            "pr_title": title,
            "pr_body": content_model.body,
            "pr_language": content_model.language,
            "pr_content_source": content_model.generated_by,
        }

    @staticmethod
    def _maintainer_rejection(submitted: Dict[str, Any]) -> Optional[str]:
        """维护者明确拒绝时返回原因。普通的提交失败（分支、网络）不算拒绝。

        GitHub 对 fork 来源被拉黑的账号返回 422，错误正文含 "user is blocked"。
        """
        if submitted.get("pr_created"):
            return None
        text = " ".join(
            str(submitted.get(key) or "") for key in ("reason", "message", "error")
        ).lower()
        if "user is blocked" in text or ("blocked" in text and "user" in text):
            return "user is blocked"
        # 维护者在 PR 上直接抱怨“别再提”的情况：记进记忆库，冷却期后不再骚扰。
        complaint_markers = (
            "do not open", "don't open", "stop submitting", "stop opening",
            "no more pull request", "please don't submit", "请勿提交",
            "不要再提", "停止提交", "别再来",
        )
        if any(marker in text for marker in complaint_markers):
            return "maintainer asked us to stop opening pull requests"
        return None

    def _collect_repo_typo_fixes(
        self, owner: str, repo: str, hit_path: str, hit_content: str,
        hit_wrong: str, hit_right: str,
        *, known_files: Optional[List[str]] = None,
    ) -> List[Dict[str, Any]]:
        """把同一仓库里能安全修复的已知错词聚合成修复清单。

        对本次涉及的每个文件（``known_files``，缺省则在本仓搜索补充）应用
        它包含的**全部**已知错词，返回 {path, content, typos, typos_fixed}。
        文档扩展名之外（代码）不做修复，避免改坏标识符。

        ``known_files`` 由 ``contribute_known_typos`` 的价值排序阶段给出：
        已经按仓内搜索枚举过一遍，再按错词逐个全球搜索一次会白烧配额
        （code search 每分钟 10 次，旧实现扩到 36 个词就是 36 次）。
        """
        import os as _os
        import re

        doc_exts = self.TYPO_DOC_EXTS
        by_path: Dict[str, Dict[str, Any]] = {}

        def _add_file(path: str, content: str) -> None:
            ext = _os.path.splitext(path)[1].lower()
            if ext not in doc_exts or not content:
                return
            entry = by_path.get(path)
            if entry is None:
                entry = {"path": path, "before": content, "after": content, "typos": []}
                by_path[path] = entry
            # 对该文件包含的所有已知错词做替换（同一 typo 用词边界、保留大小写）。
            # 计数与替换必须用同一个 flags：只换小写的 seperate，却把 Seperate 也
            # 算进 count，会让 after == before 被当成“没改动”整文件丢掉。
            # 同 ``_count_typos_in_files`` 的口径：链接文案、裸路径、围栏代码块里的
            # 命中不替换——计数处跳过了它们，这里若替换，处数就对不上、还会改坏
            # 图片路径与示例代码。
            fences = self._fenced_ranges(content)
            for wrong, right in self.KNOWN_TYPOS:
                text = entry["after"]
                replaced = 0
                pieces: List[str] = []
                cursor = 0
                for match in re.finditer(rf"\b{wrong}\b", text, re.IGNORECASE):
                    if (self._pos_in_ranges(fences, match.start())
                            or self._typo_hit_is_path_like(text, match.start())):
                        continue
                    replaced += 1
                    pieces.append(text[cursor:match.start()])
                    pieces.append(self._match_typo_case(match.group(0), right))
                    cursor = match.end()
                if replaced:
                    pieces.append(text[cursor:])
                    entry["after"] = "".join(pieces)
                    entry["typos"].append({"wrong": wrong, "right": right, "count": replaced})

        # 起点：已确认命中的文件
        _add_file(hit_path, hit_content)
        # 其余错词：在该仓库范围内搜索，补充文件。调用方已枚举过就不再搜。
        if known_files is not None:
            for path in known_files:
                if path and path not in by_path:
                    content = self.github.get_file_content(owner, repo, path)
                    if content:
                        _add_file(path, content)
        for wrong, _right in (self.KNOWN_TYPOS if known_files is None else ()):
            try:
                found = self.github.search_code(
                    f"{wrong} in:file repo:{owner}/{repo} extension:md", per_page=5
                )
            except Exception:
                continue
            if _code_search_failure(found):
                continue
            for item in found.get("items") or []:
                repo_full = (item.get("repository") or {}).get("full_name") or ""
                if repo_full != f"{owner}/{repo}":
                    continue
                path = item.get("path") or ""
                if not path or path in by_path:
                    continue
                content = self.github.get_file_content(owner, repo, path)
                if content:
                    _add_file(path, content)

        fixes: List[Dict[str, Any]] = []
        for entry in by_path.values():
            if not entry["typos"] or entry["after"] == entry["before"]:
                continue
            fixes.append({
                "path": entry["path"],
                "content": entry["after"],
                "typos": entry["typos"],
                "typos_fixed": sum(t["count"] for t in entry["typos"]),
                "wrong": entry["typos"][0]["wrong"],
                "right": entry["typos"][0]["right"],
                "context": self._typo_context(entry["before"], entry["typos"][0]["wrong"]),
            })
        return fixes

    def _count_typos_in_files(
        self, owner: str, repo: str, paths: List[str]
    ) -> "tuple[Dict[str, Dict[str, int]], List[str]]":
        """读每个文件一次，数清其中所有已知错词的处数。

        返回 ``({path: {错词: 处数}}, errors)``。文件太大（>2MB）或读不到时
        计入 ``errors``；单个文件失败由调用方容错（其余文件照常计数），
        只有全部文件都失败才会跳过这个仓。
        """
        import re
        from urllib.parse import unquote

        files: Dict[str, Dict[str, int]] = {}
        errors: List[str] = []
        for raw_path in paths:
            # 搜索命中里偶尔带 URL 编码（空格 %20）；contents API 要用解码后的路径。
            path = unquote(raw_path)
            try:
                blob = self.github.get_file(owner, repo, path)
            except Exception as exc:
                errors.append(f"{path}: {exc}")
                continue
            if not blob or not isinstance(blob.get("text"), str):
                errors.append(f"{path}: unreadable")
                continue
            text = blob["text"]
            if len(text) > 2_000_000:
                errors.append(f"{path}: too large")
                continue
            fences = self._fenced_ranges(text)
            counts = {}
            for wrong, _right in self.KNOWN_TYPOS:
                count = sum(
                    1 for match in re.finditer(rf"\b{wrong}\b", text, re.IGNORECASE)
                    if not self._pos_in_ranges(fences, match.start())
                    and not self._typo_hit_is_path_like(text, match.start())
                )
                if count:
                    counts[wrong] = count
            if counts:
                files[path] = counts
        return files, errors

    @staticmethod
    def _enclosing_bracket(text: str, pos: int) -> Optional["tuple[int, int, bool]"]:
        """返回 ``pos`` 所在的最内层 ``[...]`` 的 ``(开始下标, 结束下标, 是否紧跟 ( 或 [ 即链接文案)``。

        Markdown 里方括号有两种身份：
        - ``[显示文案](url)`` / ``[显示文案][ref]`` / ``![alt](img)``：方括号后紧跟
          ``(`` 或 ``[``，里面的词是**链接文案，改了会断链**；
        - 裸方括号（代码块、表格、普通文本）：里面的词是正文。
        不在任何方括号里返回 None。
        实现是从 ``pos`` 向前找最近的 ``[``，再向后配对 ``]``；找到后看紧跟的字符。
        多行扫描限制在 ``pos`` 后 4KB，避免大文件里一次未闭合的 ``[`` 把整轮计数拖成 O(n²)。
        """
        start = text.rfind("[", 0, pos)
        if start < 0:
            return None
        # 允许方括号跨行，但只认「开括号之后、闭括号之前」且中间没有更近的开括号。
        depth = 0
        for idx in range(start, min(len(text), pos + 4096)):
            ch = text[idx]
            if ch == "[":
                depth += 1
            elif ch == "]":
                depth -= 1
                if depth == 0:
                    end = idx
                    break
        else:
            return None
        if pos >= end:
            return None
        nxt = text[end + 1:end + 2]
        return start, end, nxt in ("(", "[")

    @staticmethod
    def _fenced_ranges(text: str) -> "list[tuple[int, int]]":
        """Markdown 围栏代码块（``` 或 ~~~）的 ``[start, end)`` 区间。

        围栏里的内容是代码/SQL/配置，里面的 ``adress``、``interupt`` 多半是
        列名或变量名，改了会改坏示例代码。未闭合的围栏一直算到文末。
        """
        ranges: list[tuple[int, int]] = []
        open_at: Optional[int] = None
        pos = 0
        for line in text.splitlines(keepends=True):
            stripped = line.lstrip()
            if stripped.startswith("```") or stripped.startswith("~~~"):
                if open_at is None:
                    open_at = pos
                else:
                    ranges.append((open_at, pos + len(line)))
                    open_at = None
            pos += len(line)
        if open_at is not None:
            ranges.append((open_at, len(text)))
        return ranges

    @staticmethod
    def _pos_in_ranges(ranges: "list[tuple[int, int]]", pos: int) -> bool:
        import bisect
        starts = [r[0] for r in ranges]
        idx = bisect.bisect_right(starts, pos) - 1
        return idx >= 0 and ranges[idx][0] <= pos < ranges[idx][1]

    @classmethod
    def _typo_hit_is_path_like(cls, text: str, pos: int) -> bool:
        """这个命中是不是「链接目标/裸路径里的词」，改了只会断链。

        两类都跳过：
        - ``[显示文案](url)`` / ``[显示文案][ref]`` / ``![alt](img)`` 的方括号里；
        - 所在 token 带路径特征：``docs/assets/x-suprise.gif``、``../foo/adress.md``、
          ``occurence_element``、``calender-element``。只看 ``pos`` 左右紧邻的一段。
        """
        bracket = cls._enclosing_bracket(text, pos)
        if bracket is not None and bracket[2]:  # 链接文案：[text](url) / [text][ref]
            return True
        left = pos
        while left > 0 and not text[left - 1].isspace() and text[left - 1] not in "([<":
            left -= 1
        right = pos
        while right < len(text) and not text[right].isspace() and text[right] not in ")]>":
            right += 1
        token = text[left:right]
        # 去掉句末标点后再判断：``seperate.`` 是正文，``x-suprise.gif`` 是路径。
        core = token.strip(".,;:!?)\"'`*~")
        return any(ch in core for ch in "/\\_.-")

    def _min_typos_per_pr(self) -> int:
        """一个 typo PR 至少要包含几处修复（读 config.yml 的 pr 段，默认 3）。"""
        import os
        if os.getenv("PR_MIN_TYPOS") is not None:
            try:
                return max(1, int(os.environ["PR_MIN_TYPOS"]))
            except ValueError:
                pass
        from .pr_quality import _load_pr_thresholds

        return max(1, _load_pr_thresholds()["min_typos_for_pr"])

    @staticmethod
    def _match_typo_case(original: str, correction: str) -> str:
        if original.isupper():
            return correction.upper()
        if original[0].isupper():
            return correction.capitalize()
        return correction

    def review_bug_issues(
        self,
        *,
        create_pr: bool = True,
        limit: int = 5,
        llm_client: Any = None,
    ) -> Dict[str, Any]:
        """审查带 bug 标签、未分配的 good first issue，并在修复明确时提 PR。

        只处理正文里同时给出「坏掉的路径」和「正确路径」的文档类 bug，
        例如链接写的文件名和仓库里的实际文件名不一致。不猜业务逻辑。
        """
        import re

        query = (
            'label:bug state:open no:assignee is:issue '
            '404 in:body "repo has" in:body'
        )
        examined = []
        items = []
        seen_repos = set()
        logger.info("开始审查明确的文档 bug")
        # 明确可修的 bug 不一定排在第一页，最多翻 4 页。
        for page in range(1, 5):
            try:
                found = self.github.search_issues(query, per_page=max(1, limit), page=page)
            except Exception as exc:
                reason = classify_github_failure({"message": str(exc)}) or "issue search failed"
                return {
                    "success": False,
                    "pr_created": False,
                    "reason": reason,
                    "error": str(exc),
                    "examined": examined,
                }
            failure = _search_failure(found, fallback="issue search failed")
            if failure:
                logger.warning(f"issue 搜索失败: {failure}")
                return {
                    "success": False,
                    "pr_created": False,
                    "reason": failure,
                    "error": failure,
                    "examined": examined,
                }
            page_items = found.get("items") or []
            items.extend(page_items)
            if len(page_items) < limit:
                break
            # 搜索接口主限额是 30 次/分钟，翻页连打会触发次级限流。
            time.sleep(2)
        for item in items:
            repo_url = item.get("repository_url") or ""
            full = repo_url.rstrip("/").split("repos/", 1)[-1] if "repos/" in repo_url else ""
            number = item.get("number")
            if "/" not in full or not number:
                continue
            owner, repo = full.split("/", 1)
            if full in seen_repos:
                examined.append({"repo": full, "issue": number, "reason": "repo already examined"})
                continue
            block = blocked_reason(full)
            if block:
                examined.append({"repo": full, "issue": number, "reason": block})
                continue
            seen_repos.add(full)
            # 先看正文里有没有明确修复。查 open PR 每个仓库两次 API，
            # 放在前面会把一整页没有明确修复的 issue 也拖进限流。
            body = item.get("body") or ""
            fix = self._explicit_doc_fix(body)
            if not fix:
                examined.append({"repo": full, "issue": number, "reason": "no explicit fix"})
                continue
            skip_reason = should_skip_repo(full, create_pr=create_pr)
            if skip_reason:
                examined.append({"repo": full, "issue": number, "reason": skip_reason})
                continue
            if self._already_has_open_pr(owner, repo):
                examined.append({"repo": full, "issue": number, "skipped": True})
                continue
            wrong, right = fix
            content = self.github.get_file_content(owner, repo, "README.md") or ""
            if wrong not in content:
                examined.append({"repo": full, "issue": number, "reason": "broken path not in README"})
                continue
            if not create_pr:
                return {
                    "success": True,
                    "pr_created": False,
                    "repo": full,
                    "issue_number": number,
                    "fix": {"from": wrong, "to": right},
                    "examined": examined,
                    "reason": "dry run",
                }
            updated = content.replace(wrong, right)
            if updated == content:
                continue
            result = self._submit_single_file_fix(
                owner,
                repo,
                "README.md",
                updated,
                wrong,
                right,
                llm_client=llm_client,
                context=self._typo_context(content, wrong),
                issue=item,
                kind="issue",
            )
            result["issue_number"] = number
            result["examined"] = examined
            if result.get("pr_created") and result.get("pr_url"):
                record_progress(full, "bug", "pr_open", findings=1, pr_url=result.get("pr_url"))
            elif result.get("success"):
                record_progress(full, "bug", "attempted",
                                note=str(result.get("reason") or "no change"))
            return result
        skipped = [item["repo"] for item in examined if item.get("skipped")]
        reason = "no bug issue with an explicit, verified fix"
        if skipped:
            reason += "; already had a PR: " + ", ".join(skipped[:5])
        return {
            "success": True,
            "pr_created": False,
            "reason": reason,
            "examined": examined,
        }

    @staticmethod
    def _explicit_doc_fix(body: str):
        """从 issue 正文提取「仓库里实际是 A，链接写的是 B」。

        只接受同时出现实际文件名和 404 链接的描述，避免凭一句话改代码。
        """
        import re

        actual = re.search(r"repo has `?([A-Za-z0-9_.-]+\.md)`?", body, re.IGNORECASE)
        broken = re.search(r"blob/[^/\s]+/([A-Za-z0-9_.-]+\.md)[`)\s].{0,40}404", body, re.IGNORECASE)
        if not actual or not broken:
            return None
        right = actual.group(1)
        wrong = broken.group(1)
        if right == wrong:
            return None
        return f"](./{wrong})", f"](./{right})"

    def _attempt_issue(
        self,
        owner: str,
        repo: str,
        *,
        create_pr: bool,
        llm_client: Any = None,
    ) -> Dict[str, Any]:
        """找一个适合新手的 issue，交给 GoalWorkItemExecutor 出补丁。

        干跑只分析，不改文件。真正修复要求 LLM 可用；测试失败时执行器不会提 PR。
        """
        issues = self.github.get_issues(
            owner, repo, state="open", labels="good first issue", per_page=5
        )
        if not issues:
            issues = self.github.get_issues(
                owner, repo, state="open", labels="help wanted", per_page=5
            )
        issue = next((item for item in issues if item.get("number")), None)
        if not issue:
            return {"success": True, "pr_created": False, "reason": "no suitable issue"}

        number = int(issue["number"])
        if not create_pr:
            return {
                "success": True,
                "pr_created": False,
                "issue_number": number,
                "issue_title": issue.get("title", ""),
                "reason": "dry run",
            }
        if llm_client is None or not hasattr(llm_client, "generate_issue_fix_plan"):
            return {
                "success": False,
                "pr_created": False,
                "issue_number": number,
                "reason": "LLM fix planner is unavailable",
            }

        from .goal_executor import GoalWorkItemExecutor

        executor = GoalWorkItemExecutor(self.github, llm_client, self.workspace, self.prs)
        result = asyncio.run(
            executor.execute(owner, repo, "issue", number, action="create_pr", create_pr=True)
        )
        result["pr_created"] = bool((result.get("mutation") or {}).get("pr_created"))
        result["pr_url"] = (result.get("pr") or {}).get("url")
        return result

    def _closed_pr_covers_typo(self, owner: str, repo: str, path: str, typo: str):
        """本账号被维护者关掉的 PR 是否已经改过同一文件的同一错词。

        返回 (是否命中, 失败原因)。只看本账号的已关闭 PR，别人关掉的不拦。
        查不到或接口失败时不拦，交给后面的开放 PR 检查。
        """
        try:
            login = self.github.get_authenticated_user() or ""
        except Exception:
            return False, None
        if not isinstance(login, str) or not login:
            return False, None
        try:
            closed = self.github.get_pull_requests(owner, repo, state="closed", per_page=20)
        except Exception as exc:
            reason = classify_github_failure({"message": str(exc)})
            return False, reason
        if not isinstance(closed, list):
            return False, classify_github_failure(closed)
        for pr in closed:
            if not isinstance(pr, dict):
                continue
            author = (pr.get("user") or {}).get("login") or ""
            if not isinstance(author, str) or author.lower() != login.lower():
                continue
            title = pr.get("title") if isinstance(pr.get("title"), str) else ""
            if path not in title or typo.lower() not in title.lower():
                continue
            return True, None
        return False, None

    def _list_open_pulls(self, owner: str, repo: str):
        """返回 (开放 PR 列表, 失败原因)。鉴权、权限、限流要交给调用方停掉写入。"""
        try:
            existing = self.github.get_pull_requests(owner, repo, state="open", per_page=30)
        except Exception as exc:
            reason = classify_github_failure({"message": str(exc)})
            if reason:
                return [], reason
            logger.debug(f"读取 {owner}/{repo} 开放 PR 失败: {exc}")
            return [], None
        if isinstance(existing, list):
            return [item for item in existing if isinstance(item, dict)], None
        reason = classify_github_failure(existing)
        if reason:
            return [], reason
        return [], None

    def _open_pr_covers_typo(
        self,
        owner: str,
        repo: str,
        pr: Dict[str, Any],
        path: str,
        typo: str,
    ):
        """再查这个开放 PR 的文件名和 patch。返回 (是否重复, 失败原因)。"""
        if pr.get("merged_at"):
            return False, None
        state = str(pr.get("state") or "open").strip().lower()
        if state != "open":
            return False, None
        number = _pull_number(pr)
        if number is None:
            return False, "无法读取已有 pull request 的文件"
        try:
            records = self.github.get_pull_request_files(owner, repo, number)
        except Exception as exc:
            reason = classify_github_failure({"message": str(exc)}) or "无法读取已有 pull request 的文件"
            return False, reason
        if not isinstance(records, list):
            reason = classify_github_failure(records) or "无法读取已有 pull request 的文件"
            return False, reason
        return open_pr_duplicates_typo(pr, path, typo, records), None

    def _login_owns_any(self, pulls: List[Dict[str, Any]]) -> bool:
        """这些开放 PR 里是否已有本账号的。用户读不出来时不把整仓判成自己的。"""
        try:
            login = self.github.get_authenticated_user() or ""
        except Exception as exc:
            logger.debug(f"读取当前用户失败，跳过本账号 PR 检查: {exc}")
            return False
        if not isinstance(login, str) or not login:
            return False
        for pr in pulls:
            head = (pr.get("user") or {}).get("login") or ""
            if isinstance(head, str) and head.lower() == login.lower():
                return True
        return False

    def _already_has_open_pr(self, owner: str, repo: str) -> bool:
        """本 token 账号是否已对目标仓库有未关闭 PR，避免重复蹭。"""
        try:
            login = self.github.get_authenticated_user() or ""
        except Exception as exc:
            logger.debug(f"读取当前用户失败，跳过重复 PR 检查: {exc}")
            return False
        if not isinstance(login, str) or not login:
            return False
        try:
            existing = self.github.get_pull_requests(owner, repo, state="open", per_page=30)
        except Exception as exc:
            logger.debug(f"读取 {owner}/{repo} 开放 PR 失败: {exc}")
            return False
        if not isinstance(existing, list):
            return False
        for pr in existing:
            if not isinstance(pr, dict):
                continue
            head = (pr.get("user") or {}).get("login") or ""
            if isinstance(head, str) and head.lower() == login.lower():
                return True
        return False

    # ------------------------------------------------------------------ #
    # 内部
    # ------------------------------------------------------------------ #
    def _legacy_api_adapter(self):
        """把新 GitHubClient 适配成 issue_analyzer 期望的旧 github_api 接口。"""
        client = self.github

        class _Adapter:
            async def get_issues(self, repo_full_name, state="open", labels=None, limit=30):
                owner, repo = repo_full_name.split("/", 1)
                return client.get_issues(owner, repo, state=state, labels=",".join(labels) if labels else None, per_page=limit)

        return _Adapter()

    @staticmethod
    def _format_result(sub: PRSubmission, extra: Optional[Dict] = None) -> Dict[str, Any]:
        r = {
            "success": sub.success,
            "pr_created": sub.success,
            "pr_url": sub.pr_url,
            "pr_number": sub.pr_number,
            "branch": sub.branch_name,
            "message": sub.message,
        }
        if extra:
            r.update(extra)
        return r

def _apply_inline(content: str, fix: Dict[str, Any]) -> str:
    """把 fix_content 返回的 before/after 行内替换落到完整文件内容上。"""
    before = fix.get("before") or ""
    after = fix.get("after") or ""
    return content.replace(before, after, 1) if before else content


def _finding_context(content: str, line: int, radius: int = 3) -> Optional[str]:
    """给 PR 文案提供命中行附近的上下文。"""
    lines = content.splitlines()
    index = max(0, int(line) - 1)
    start = max(0, index - radius)
    end = min(len(lines), index + radius + 1)
    snippet = "\n".join(lines[start:end]).strip()
    return snippet[:1200] or None

def _aggregate_fix_details(prepared: List[Dict[str, Any]]) -> str:
    lines = []
    for item in prepared:
        wrong, right = item.get("wrong"), item.get("right")
        if wrong and right:
            lines.append(f"- `{item['path']}`: `{wrong}` -> `{right}`")
        else:
            lines.append(f"- `{item['path']}`")
    return "\n".join(lines)


def _append_suspicion(verdict, suspicious: List[str]):
    """把“改动碰到 URL/标识符”并入质量判定（即使其他项都通过也要拦）。"""
    if not suspicious:
        return verdict
    from .pr_quality import QualityVerdict, SUSPICIOUS_TARGET

    return QualityVerdict(
        ok=False,
        code=SUSPICIOUS_TARGET,
        reasons=list(verdict.reasons) + suspicious,
        metrics=verdict.metrics,
    )
