"""
TypoMasterAgent — the single product-facing agent base.

TypoMasterAgent owns the conversation: Claude (via the Claude Agent SDK) decides
which capability to invoke, reads the structured result, and decides the next
step. The deterministic typo domain work lives in ``TypoPipeline`` and is
exposed to the loop as native tools::

    run_typo_workflow / run_bug_review / discover_repositories / plan_github_goal
    scan_repository / fix_typos / create_pull_request
    execute_skill / list_capabilities / call_mcp_tool

``TypoPipeline`` drives its workflows through LangGraph state graphs
(``src/agents/typo_workflow_graph.py``): scan → evaluate quality → fix →
decide PR → create PR → report → finalize, with conditional edges that
short-circuit on error or "nothing to fix". Batch discovery runs the
single-project graph once per repository.

The transport concerns (SDK config, MCP tool server, event normalization) live
in ``src/agent_framework/claude_sdk_runtime.py``; tool schemas/handlers in
``src/agent_framework/agent_tools.py``.
"""

from __future__ import annotations

import asyncio
import json
import os
from dataclasses import dataclass
from typing import Any, AsyncIterator, Dict, List, Optional

from ..agent_framework.agent_tools import TOOL_DEFINITIONS, build_handlers, wrap_as_sdk_tools
from ..agent_framework.base_agent import AgentConfig, BaseAgent
from ..agent_framework.claude_sdk_runtime import (
    MCP_SERVER_NAME,
    ClaudeSdkConfig,
    build_mcp_server,
    build_options,
    normalize_message,
)
from ..agent_framework.logger import get_logger

logger = get_logger(__name__)

PRODUCT_TOOL_NAMES = [d["name"] for d in TOOL_DEFINITIONS]


@dataclass
class AgentProviderConfig:
    """Which loop drives conversation: ``agentic`` (TypoMasterAgent) or ``legacy``."""

    provider: str = "agentic"
    model: str = ""
    max_turns: int = 8
    allow_tools: bool = True
    permission_mode: str = "default"
    api_base_url: str = ""
    api_key: str = ""

    @classmethod
    def from_config(cls, config: Dict[str, Any]) -> "AgentProviderConfig":
        full = ClaudeSdkConfig.from_config(config)
        provider = (
            str(
                ((config or {}).get("agent", {}) or {}).get("provider")
                or ((config or {}).get("agent", {}) or {}).get("loop")
                or "agentic"
            )
            .strip()
            .lower()
        )
        if provider in {"typo_master_agent", "claude_sdk"}:
            provider = "agentic"
        sdk_cfg = ((config or {}).get("agent", {}) or {}).get("claude_sdk", {}) or {}
        return cls(
            provider=provider,
            model=full.model,
            max_turns=int(sdk_cfg.get("max_turns", 8) or 8),
            allow_tools=bool(sdk_cfg.get("allow_tools", True)),
            permission_mode=str(sdk_cfg.get("permission_mode", "default")),
            api_base_url=full.api_base_url,
            api_key=full.api_key,
        )

    def sdk_config(self) -> ClaudeSdkConfig:
        return ClaudeSdkConfig(
            enabled=self.provider == "agentic",
            model=self.model,
            max_turns=self.max_turns,
            allow_tools=self.allow_tools,
            permission_mode=self.permission_mode,
            api_base_url=self.api_base_url,
            api_key=self.api_key,
        )


# ---------------------------------------------------------------------------
# Deterministic typo steps + LangGraph workflows (shared by tools and callers)
# ---------------------------------------------------------------------------


class TypoPipeline:
    """
    Deterministic typo/bug work: clone → scan → quality → fix → decide → PR → report.

    The single-repo and batch workflows are compiled **LangGraph** state graphs
    (``typo_workflow_graph.build_single_project_graph`` / ``build_batch_projects_graph``).
    Individual steps remain callable as tools so the agentic loop can run a
    single step when it doesn't need the whole graph.
    """

    def __init__(
        self,
        github_token: Optional[str] = None,
        work_dir: str = "./work",
        llm_client: Any = None,
    ):
        self.github_token = github_token
        self.work_dir = work_dir
        self.llm_client = llm_client

        self.discovery_agent: Any = None
        self.scanner_agent: Any = None
        self.quality_evaluator_agent: Any = None
        self.fixer_agent: Any = None
        self.decision_agent: Any = None
        self.pr_creator_agent: Any = None
        self.report_generator_agent: Any = None
        self.bug_scanner_agent: Any = None
        self.bug_fixer_agent: Any = None

        self.translator: Any = None
        self.issue_analyzer: Any = None
        self.contribution_evaluator: Any = None

        # Compiled LangGraph workflows (built in ``initialize``).
        self.single_project_graph: Any = None
        self.batch_projects_graph: Any = None

    async def initialize(self) -> None:
        from .bug_fixer_agent import BugFixerAgent
        from .bug_scanner_agent import BugScannerAgent
        from .decision_agent import DecisionAgent
        from .pr_creator_agent import PRCreatorAgent
        from .project_discovery_agent import ProjectDiscoveryAgent
        from .quality_evaluator_agent import QualityEvaluatorAgent
        from .report_generator_agent import ReportGeneratorAgent
        from .typo_fixer_agent import TypoFixerAgent
        from .typo_scanner_agent import TypoScannerAgent

        self.discovery_agent = ProjectDiscoveryAgent(github_token=self.github_token)
        self.scanner_agent = TypoScannerAgent()
        self.quality_evaluator_agent = QualityEvaluatorAgent()
        self.fixer_agent = TypoFixerAgent()
        self.decision_agent = DecisionAgent(llm_client=self.llm_client)
        self.pr_creator_agent = PRCreatorAgent(
            github_token=self.github_token, llm_client=self.llm_client
        )
        self.report_generator_agent = ReportGeneratorAgent()
        self.bug_scanner_agent = BugScannerAgent()
        self.bug_fixer_agent = BugFixerAgent()

        for agent in self._sub_agents():
            await agent.initialize()

        from ..web3_typo_hunter.translator.document_translator import DocumentTranslator
        from ..web3_typo_hunter.issue_finder.issue_analyzer import IssueAnalyzer
        from ..web3_typo_hunter.issue_finder.contribution_evaluator import ContributionEvaluator
        from ..web3_typo_hunter.utils.github_api import GitHubAPI

        github_api = GitHubAPI(self.github_token) if self.github_token else None
        self.translator = DocumentTranslator(llm_client=self.llm_client)
        self.issue_analyzer = IssueAnalyzer(github_api=github_api, llm_client=self.llm_client)
        self.contribution_evaluator = ContributionEvaluator(llm_client=self.llm_client)

        # Compile the LangGraph workflows over this pipeline's step methods.
        from .typo_workflow_graph import build_batch_projects_graph, build_single_project_graph

        self.single_project_graph = build_single_project_graph(self)
        self.batch_projects_graph = build_batch_projects_graph(self)
        logger.info("TypoPipeline initialized with LangGraph single/batch workflows")

    def _sub_agents(self) -> List[Any]:
        return [
            self.discovery_agent,
            self.scanner_agent,
            self.quality_evaluator_agent,
            self.fixer_agent,
            self.decision_agent,
            self.pr_creator_agent,
            self.report_generator_agent,
            self.bug_scanner_agent,
            self.bug_fixer_agent,
        ]

    async def stop(self) -> None:
        for agent in self._sub_agents():
            if not agent:
                continue
            try:
                await agent.stop()
            except Exception as exc:  # pragma: no cover - best effort
                logger.warning(f"Failed to stop sub-agent cleanly: {exc}")

    def set_github_token(self, token: Optional[str]) -> None:
        """Update request-scoped GitHub clients without persisting the token."""
        self.github_token = token
        if self.discovery_agent is not None:
            self.discovery_agent.github_token = token
            from ..web3_typo_hunter.core import GitHubClient

            self.discovery_agent._client = GitHubClient(token=token)
        if self.pr_creator_agent is not None:
            self.pr_creator_agent.github_token = token
        if self.issue_analyzer is not None:
            from ..web3_typo_hunter.utils.github_api import GitHubAPI

            self.issue_analyzer.github_api = GitHubAPI(token) if token else None

    # -- discovery ---------------------------------------------------------

    async def discover(self, days: int = 30, min_stars: int = 100, limit: int = 5) -> Dict[str, Any]:
        if not self.discovery_agent:
            return {"success": False, "error": "Discovery agent not initialized"}
        try:
            result = await self.discovery_agent.process_task(
                {"type": "search_projects", "days": days, "min_stars": min_stars, "limit": limit}
            )
            if "error" in result:
                return {"success": False, "error": result["error"]}
            projects = [
                {
                    "owner": repo.get("owner", {}).get("login", ""),
                    "name": repo.get("name", ""),
                    "stars": repo.get("stargazers_count", 0),
                    "full_name": repo.get("full_name", ""),
                    "description": repo.get("description", ""),
                    "url": repo.get("html_url", ""),
                }
                for repo in result.get("repos", [])
            ]
            return {"success": True, "projects": projects, "count": len(projects)}
        except Exception as exc:
            logger.error(f"Error in project discovery: {exc}")
            return {"success": False, "error": str(exc)}

    # -- clone + scan ------------------------------------------------------

    async def _ensure_clone(self, owner: str, repo: str) -> tuple[Optional[str], Optional[str]]:
        from ..tools.file_tools import file_exists
        from ..tools.git_tools import git_clone

        # 用户屏蔽：分析阶段（clone 之前）就拒绝。
        try:
            from ..web3_typo_hunter.core.repo_blocklist import blocked_reason

            block = blocked_reason(f"{owner}/{repo}")
            if block:
                return None, block
        except Exception:  # pragma: no cover - blocklist is best effort
            logger.warning("blocklist check failed for %s/%s", owner, repo)

        repo_path = f"{self.work_dir}/{owner}/{repo}"
        repo_url = f"https://github.com/{owner}/{repo}.git"
        try:
            if not await file_exists(f"{repo_path}/.git"):
                logger.info(f"Cloning repository: {repo_url}")
                await git_clone(repo_url, repo_path)
            return repo_path, None
        except PermissionError as exc:
            # A disabled permission is a clean "not allowed", not a crash.
            return None, str(exc)
        except Exception as exc:
            logger.error(f"Error cloning {owner}/{repo}: {exc}")
            return None, str(exc)

    async def scan(self, owner: str, repo: str) -> Dict[str, Any]:
        repo_path, error = await self._ensure_clone(owner, repo)
        if error:
            return {"success": False, "error": error}
        return await self.scan_path(repo_path)

    async def get_project_info(self, owner: str, repo: str) -> Dict[str, Any]:
        """Project metadata used by the PR-decision node (stars, acceptance rate...)."""
        if not self.discovery_agent:
            return {}
        try:
            result = await self.discovery_agent.process_task(
                {"type": "analyze_project", "owner": owner, "repo": repo}
            )
            if isinstance(result, dict) and "error" not in result:
                return result
        except Exception as exc:  # pragma: no cover - enrichment is best effort
            logger.warning(f"Project info analysis failed for {owner}/{repo}: {exc}")
        return {}

    async def scan_path(self, repo_path: str) -> Dict[str, Any]:
        if not self.scanner_agent:
            return {"success": False, "error": "Scanner agent not initialized"}
        try:
            scan_result = await self.scanner_agent.process_task(
                {"type": "scan_repo", "repo_path": repo_path}
            )
            if "error" in scan_result:
                return {"success": False, "error": scan_result["error"]}

            typos_list: List[Dict[str, Any]] = []
            for file_result in scan_result.get("results", []):
                file_path = file_result.get("file_path", "")
                for typo in file_result.get("typos", []):
                    typos_list.append(
                        {"file": file_path, "typo": typo.get("typo", ""), "correction": typo.get("correction", "")}
                    )
            return {
                "success": True,
                "total_typos": scan_result.get("total_typos", 0),
                "files_with_typos": scan_result.get("files_with_typos", 0),
                "repo_path": repo_path,
                "typos_list": typos_list,
                "detailed_results": scan_result.get("results", []),
            }
        except Exception as exc:
            logger.error(f"Error scanning repository: {exc}")
            return {"success": False, "error": str(exc)}

    # -- quality -----------------------------------------------------------

    async def evaluate_quality(self, scan_result: Dict[str, Any]) -> Dict[str, Any]:
        if not self.quality_evaluator_agent:
            return {"success": False, "error": "Quality evaluator agent not initialized"}
        detailed_results = scan_result.get("detailed_results", [])
        if not detailed_results:
            return {"success": True, "average_quality_score": 1.0, "files_evaluated": 0, "refined_detailed_results": []}

        evaluated_files: List[Dict[str, Any]] = []
        refined_detailed_results: List[Dict[str, Any]] = []
        total_score = 0.0
        score_count = 0
        for file_result in detailed_results:
            file_path, typos = file_result.get("file_path"), file_result.get("typos", [])
            if not file_path or not typos:
                continue
            evaluation = await self.quality_evaluator_agent.process_task(
                {"type": "evaluate_fixes", "file_path": file_path, "typos": typos}
            )
            if isinstance(evaluation, dict):
                evaluated_files.append(
                    {
                        "file_path": file_path,
                        "quality_score": evaluation.get("quality_score", 0.0),
                        "quality_acceptable": evaluation.get("quality_acceptable", False),
                        "passed_typos": evaluation.get("passed_typos", 0),
                        "total_typos": evaluation.get("total_typos", 0),
                    }
                )
                total_score += float(evaluation.get("quality_score", 0.0))
                score_count += 1
                refined_detailed_results.append(
                    {"file_path": file_path, "typos": evaluation.get("evaluated_typos", [])}
                )
        average = (total_score / score_count) if score_count else 0.0
        return {
            "success": True,
            "average_quality_score": round(average, 4),
            "files_evaluated": len(evaluated_files),
            "file_evaluations": evaluated_files,
            "refined_detailed_results": refined_detailed_results,
        }

    # -- fix ---------------------------------------------------------------

    async def fix(self, files: List[Dict[str, Any]]) -> Dict[str, Any]:
        if not self.fixer_agent:
            return {"success": False, "error": "Fixer agent not initialized"}
        files_to_fix = [
            {"file_path": f.get("file_path", ""), "typos": f.get("typos", [])}
            for f in files
            if f.get("file_path") and f.get("typos")
        ]
        if not files_to_fix:
            return {"success": True, "total_typos_fixed": 0, "files_fixed": 0}
        try:
            fix_result = await self.fixer_agent.process_task({"type": "fix_files", "files": files_to_fix})
            if fix_result.get("success") is False or "error" in fix_result:
                return {
                    "success": False,
                    "error": fix_result.get("error", "Failed to fix typos"),
                    "total_typos_fixed": fix_result.get("total_typos_fixed", 0),
                    "files_fixed": fix_result.get("files_fixed", 0),
                }
            return {
                "success": True,
                "total_typos_fixed": fix_result.get("total_typos_fixed", 0),
                "files_fixed": fix_result.get("files_fixed", 0),
                "fix_results": fix_result.get("results", []),
            }
        except Exception as exc:
            logger.error(f"Error fixing typos: {exc}")
            return {"success": False, "error": str(exc)}

    # -- decide ------------------------------------------------------------

    async def decide_pr(
        self,
        *,
        typos_fixed: int,
        quality_score: float = 0.0,
        typos_found: int = 0,
        project_info: Optional[Dict[str, Any]] = None,
        create_pr: bool = True,
    ) -> Dict[str, Any]:
        if not create_pr:
            return {"should_create_pr": False, "reason": "create_pr flag is disabled", "source": "workflow_input"}
        if typos_fixed <= 0:
            return {"should_create_pr": False, "reason": "No applied fixes", "source": "workflow_state"}
        if not self.decision_agent:
            return {"should_create_pr": True, "reason": "Decision agent unavailable; default allow", "source": "fallback"}

        project_info = project_info or {}
        stars = int(project_info.get("stars", 100) or 100)
        acceptance_rate = float(project_info.get("acceptance_rate", 0.0) or 0.0)
        recent_prs = int(project_info.get("recent_prs", 0) or 0)
        activity_score = min(100, int(acceptance_rate * 100) + recent_prs * 2)
        decision = await self.decision_agent.process_task(
            {
                "type": "should_create_pr",
                "project": {"stars": stars, "activity_score": activity_score},
                "typos_found": typos_found,
                "quality_score": quality_score,
            }
        )
        should_create = bool(decision.get("should_create", False))
        return {
            "should_create_pr": should_create,
            "reason": "DecisionAgent approval" if should_create else "; ".join(decision.get("reasons", [])),
            "source": "decision_agent",
            "factors": decision.get("factors", {}),
        }

    # -- PR ----------------------------------------------------------------

    async def create_pr(self, owner: str, repo: str, repo_path: str, changes: List[Dict[str, Any]]) -> Dict[str, Any]:
        if not self.pr_creator_agent:
            return {"success": False, "error": "PR creator agent not initialized"}
        if not changes:
            return {"success": False, "error": "No changes to submit"}
        # 记忆库拦截：被维护者拒绝过、或仍在冷却期的仓库不再骚扰。
        try:
            from ..web3_typo_hunter.core.pr_memory import should_skip_repo

            skip_reason = should_skip_repo(f"{owner}/{repo}")
            if skip_reason:
                logger.info(f"Skipping PR for {owner}/{repo}: {skip_reason}")
                await self._remember_pr_outcome(f"{owner}/{repo}", {"skipped": True, "reason": skip_reason})
                return {"success": False, "pr_created": False, "skipped": True, "reason": skip_reason}
        except Exception as exc:  # pragma: no cover - memory is best effort
            logger.warning(f"PR memory check failed for {owner}/{repo}: {exc}")
        try:
            pr_result = await self.pr_creator_agent.process_task(
                {"type": "create_pr", "owner": owner, "repo": repo, "repo_path": repo_path, "changes": changes}
            )
            if "error" in pr_result:
                return {"success": False, "error": pr_result["error"]}
            result = {"success": True, "pr_number": pr_result.get("pr_number"), "pr_url": pr_result.get("pr_url")}
            self._remember_created_pr(owner, repo, result, pr_result)
            await self._remember_pr_outcome(f"{owner}/{repo}", result)
            return result
        except Exception as exc:
            logger.error(f"Error creating PR: {exc}")
            return {"success": False, "error": str(exc)}

    @staticmethod
    def _remember_created_pr(owner: str, repo: str, result: Dict[str, Any], pr_result: Dict[str, Any]) -> None:
        """把新建 PR 写进记忆库，供下一轮冷却/风格学习使用。"""
        try:
            from ..web3_typo_hunter.core.pr_memory import remember_pr

            # pr_result 直接来自 PRCreatorAgent：有语言/来源/改动数；result 有最终 PR 地址。
            remember_pr(
                repo=f"{owner}/{repo}",
                pr_url=result.get("pr_url") or pr_result.get("pr_url"),
                kind="typo_batch",
                language=pr_result.get("pr_language"),
                content_source=pr_result.get("pr_content_source"),
                files_changed=len(pr_result.get("changes") or []) or 1,
                title=pr_result.get("title"),
                body=pr_result.get("body") or pr_result.get("pr_body"),
            )
        except Exception as exc:  # pragma: no cover
            logger.warning(f"Failed to record PR memory for {owner}/{repo}: {exc}")

    # -- report ------------------------------------------------------------

    async def report(self, data: Dict[str, Any]) -> Dict[str, Any]:
        if not self.report_generator_agent:
            return {"success": False, "error": "Report generator agent not initialized"}
        owner, repo = data.get("owner", ""), data.get("repo", "")
        try:
            report_result = await self.report_generator_agent.process_task(
                {
                    "type": "generate_typo_fix_report",
                    "results": [
                        {
                            "project": f"{owner}/{repo}",
                            "scan_summary": {
                                "total_typos": data.get("scan_result", {}).get("total_typos", 0),
                                "files_with_typos": data.get("scan_result", {}).get("files_with_typos", 0),
                            },
                            "quality_summary": data.get("quality_result", {}),
                            "fix_summary": {
                                "total_typos_fixed": data.get("fix_result", {}).get("total_typos_fixed", 0),
                                "files_fixed": data.get("fix_result", {}).get("files_fixed", 0),
                            },
                            "pr_summary": {
                                "should_create_pr": data.get("pr_decision", {}).get("should_create_pr"),
                                "decision_reason": data.get("pr_decision", {}).get("reason"),
                                "pr_created": data.get("pr_result", {}).get("success", False),
                                "pr_number": data.get("pr_result", {}).get("pr_number"),
                                "pr_url": data.get("pr_result", {}).get("pr_url"),
                            },
                            "typos_list": data.get("scan_result", {}).get("typos_list", []),
                        }
                    ],
                    "output_file": f"{self.work_dir}/{owner}_{repo}_report.md",
                }
            )
            if "error" in report_result:
                return {"success": False, "error": report_result["error"]}
            return {"success": True, "report_file": report_result.get("output_file", "")}
        except Exception as exc:
            logger.error(f"Error generating report: {exc}")
            return {"success": False, "error": str(exc)}

    @staticmethod
    def _record_stage(owner: str, repo: str, kind: str, stage: str, *, findings: int = 0) -> None:
        """把某仓库某维度的进展写进分类型进度记忆（失败不阻断主流程）。"""
        try:
            from ..web3_typo_hunter.core.repo_progress import record_progress

            record_progress(f"{owner}/{repo}", kind, stage, findings=findings)
        except Exception as exc:  # pragma: no cover
            logger.warning("failed to record %s progress for %s/%s: %s", kind, owner, repo, exc)

    # -- end-to-end flows (LangGraph state graphs) -------------------------

    async def run_single_project(self, owner: str, repo: str, create_pr: bool = True) -> Dict[str, Any]:
        """Drive the single-repository workflow through its compiled graph."""
        if not self.single_project_graph:
            return {"success": False, "error": "Single project graph is not initialized",
                    "owner": owner, "repo": repo}
        final_state = await self.single_project_graph.ainvoke(
            {"owner": owner, "repo": repo, "create_pr": create_pr}
        )
        result = final_state.get("result")
        if isinstance(result, dict):
            if result.get("pr_created"):
                self._record_stage(owner, repo, "typo", "pr_open",
                                   findings=result.get("typos_fixed", 0))
            elif result.get("success"):
                self._record_stage(owner, repo, "typo", "attempted",
                                   findings=result.get("typos_found", 0))
            return result
        return {"success": False, "error": "Single project workflow finished without result",
                "owner": owner, "repo": repo}

    async def run_batch_projects(
        self, days: int = 30, min_stars: int = 100, limit: int = 5, create_pr: bool = True
    ) -> Dict[str, Any]:
        """Drive discovery + per-repo workflows through the batch graph."""
        if not self.batch_projects_graph:
            return {"success": False, "error": "Batch projects graph is not initialized",
                    "total_projects": 0, "projects_processed": 0,
                    "total_typos_found": 0, "total_typos_fixed": 0,
                    "total_prs_created": 0, "results": []}
        final_state = await self.batch_projects_graph.ainvoke(
            {"days": days, "min_stars": min_stars, "limit": limit, "create_pr": create_pr}
        )
        result = final_state.get("result")
        if isinstance(result, dict):
            return result
        return {"success": False, "error": "Batch workflow finished without result",
                "total_projects": 0, "projects_processed": 0, "results": []}

    async def run_bug_review(self, owner: str, repo: str, create_pr: bool = True) -> Dict[str, Any]:
        repo_path, error = await self._ensure_clone(owner, repo)
        if error:
            return {"success": False, "error": error, "bugs_found": 0, "bugs_fixed": 0,
                    "pr_created": False, "owner": owner, "repo": repo}
        try:
            scan_result = await self.bug_scanner_agent.process_task({"type": "scan_repo", "repo_path": repo_path})
            if "error" in scan_result:
                return {"success": False, "error": scan_result["error"], "owner": owner, "repo": repo}
            patterns = scan_result.get("patterns", [])
            filter_result = await self.bug_scanner_agent.process_task(
                {"type": "filter_patterns", "patterns": patterns, "min_severity": "high"}
            )
            filtered = filter_result.get("filtered_patterns", [])
            if not filtered:
                return {"success": True, "bugs_found": scan_result.get("total_patterns", 0),
                        "bugs_fixed": 0, "pr_created": False, "owner": owner, "repo": repo,
                        "message": "No bug patterns found"}

            fix_result = await self.bug_fixer_agent.process_task(
                {"type": "fix_patterns", "patterns": filtered, "repo_path": repo_path}
            )
            fixed_count = fix_result.get("fixed_count", 0)
            pr_created = False
            by_severity = scan_result.get("by_severity", {})
            if create_pr and fixed_count > 0 and (by_severity.get("critical") or by_severity.get("high")):
                changes = [
                    {"file": r.get("file_path", ""), "typos": r.get("fixed_count", 0)}
                    for r in fix_result.get("results", [])
                    if r.get("file_path") and r.get("fixed_count", 0) > 0
                ]
                pr_created = bool((await self.create_pr(owner, repo, repo_path, changes)).get("success"))
            self._record_stage(owner, repo, "bug", "pr_open" if pr_created else "attempted",
                               findings=scan_result.get("total_patterns", 0))
            return {"success": True, "bugs_found": scan_result.get("total_patterns", 0),
                    "bugs_fixed": fixed_count, "pr_created": pr_created, "owner": owner, "repo": repo}
        except Exception as exc:
            logger.error(f"Error in bug review: {exc}")
            return {"success": False, "error": str(exc), "owner": owner, "repo": repo}


# ---------------------------------------------------------------------------
# The agent
# ---------------------------------------------------------------------------


class TypoMasterAgent(BaseAgent):
    """
    The product agent: Claude-SDK-driven agentic loop + deterministic typo tools.

    """

    def __init__(
        self,
        github_token: Optional[str] = None,
        work_dir: Optional[str] = None,
        llm_client: Any = None,
        provider_config: Optional[AgentProviderConfig] = None,
        pipeline: Optional[TypoPipeline] = None,
    ):
        config = AgentConfig(
            name="TypoMasterAgent",
            version="1.0.0",
            description="Agentic typo/contribution agent: SDK loop + deterministic typo tools",
            max_retries=3,
            timeout=3600.0,
            enable_memory=True,
            memory_backend="hybrid",
        )
        super().__init__(config)

        self.github_token = github_token
        self.work_dir = work_dir or "./work"
        self.llm_client = llm_client
        self.provider_config = provider_config or AgentProviderConfig()
        self._owns_pipeline = pipeline is None
        self.pipeline = pipeline or TypoPipeline(github_token, self.work_dir, llm_client)

        self._sdk_client: Any = None
        self._tool_runtime: Any = None  # SDK-facing runtime façade (injected by product runtime)
        self._mcp_server_config: Any = None
        self._registered_tools: List[str] = []
        self.workflow_history: List[Dict[str, Any]] = []
        self.sku_manager: Any = None

    # -- lifecycle ---------------------------------------------------------

    async def on_initialize(self) -> None:
        from pathlib import Path

        from ..agent_framework.sku_system import SKUManager

        # User-installed SKUs extend the capability registry; they are not a
        # separate loop. The directory is optional.
        self.sku_manager = SKUManager(self)
        self.sku_manager.loader.sku_dir = Path("./skus")
        try:
            await self.sku_manager.initialize()
        except Exception as exc:  # pragma: no cover - SKU load is best effort
            logger.warning(f"SKU manager not initialized: {exc}")

        await self.pipeline.initialize()
        # Register tools eagerly so get_capabilities reflects them even before
        # the first chat; the SDK client picks up the same MCP server config.
        await self.register_tools()
        await self._load_workflow_history()

    async def on_start(self) -> None:
        logger.info("TypoMasterAgent started")

    async def on_stop(self) -> None:
        await self._close_sdk_client()
        if getattr(self, "sku_manager", None):
            for sku_name in list(self.sku_manager.loaded_skus.keys()):
                try:
                    await self.sku_manager.unload_sku(sku_name)
                except Exception as exc:
                    logger.warning(f"Failed to unload SKU {sku_name}: {exc}")
            self.sku_manager = None
        if self._owns_pipeline:
            await self.pipeline.stop()
        logger.info("TypoMasterAgent stopped")

    async def on_pause(self) -> None:
        logger.info("TypoMasterAgent paused")

    async def on_resume(self) -> None:
        logger.info("TypoMasterAgent resumed")

    async def _load_workflow_history(self) -> None:
        try:
            experiences = await self.memory_manager.get_similar_experiences("workflow", limit=20)
            for exp in experiences:
                if exp.metadata and "result" in exp.metadata:
                    self.workflow_history.append(exp.metadata)
        except Exception as exc:  # pragma: no cover - memory best effort
            logger.warning(f"Failed to load workflow history: {exc}")

    # -- capabilities ------------------------------------------------------

    def get_capabilities(self) -> Dict[str, Any]:
        llm_enabled = bool(self.llm_client and getattr(self.llm_client, "is_enabled", False))
        return {
            "success": True,
            "framework": "TypoMasterAgent",
            "agent": {
                "name": self.config.name,
                "version": self.config.version,
                "loop": self.provider_config.provider,
                "model": self.provider_config.model or os.getenv("ANTHROPIC_MODEL", ""),
                "tools_count": len(self._registered_tools) or len(PRODUCT_TOOL_NAMES),
            },
            "workflows": {
                "single_project": True,
                "batch_projects": True,
                "bug_review": True,
                "security_review": True,
                "document_translation": self.pipeline.translator is not None,
                "issue_discovery": self.pipeline.issue_analyzer is not None,
                "contribution_evaluation": self.pipeline.contribution_evaluator is not None,
            },
            "pipeline_nodes": [
                "scan_project",
                "evaluate_quality",
                "fix_typos",
                "decide_pr",
                "create_pull_request",
                "generate_report",
            ],
            "orchestration": {
                "engine": "LangGraph",
                "single_project_graph": self.pipeline.single_project_graph is not None,
                "batch_projects_graph": self.pipeline.batch_projects_graph is not None,
            },
            "pr_memory": self._pr_memory_capabilities(),
            "repo_memory": self._repo_memory_capabilities(),
            "pr_quality": self._pr_quality_capabilities(),
            "tools": self._registered_tools or PRODUCT_TOOL_NAMES,
            "features": {
                "agentic_loop": self.provider_config.provider == "agentic",
                "native_tool_calling": True,
                "langgraph_orchestration": True,
                "project_discovery": True,
                "typo_scan": True,
                "quality_evaluation": True,
                "typo_fix": True,
                "pr_decision": True,
                "pr_creation": True,
                "report_generation": True,
                "llm_decision_support": llm_enabled,
                "document_translation": self.pipeline.translator is not None,
                "issue_discovery": self.pipeline.issue_analyzer is not None,
                "contribution_evaluation": self.pipeline.contribution_evaluator is not None,
            },
            "llm": {
                "enabled": llm_enabled,
                "model": getattr(getattr(self.llm_client, "config", None), "model", None),
            },
            "limitations": [
                "Pycorrector (Chinese-text backend) returns empty results if kenlm/model assets are missing; "
                "English typo detection falls back to pyspellchecker",
                "GitHub API rate limits apply when scanning/discovery at scale",
            ],
        }

    async def _remember_pr_outcome(self, repo: str, result: Dict[str, Any]) -> None:
        """把一次 PR 决策/结果写进统一记忆库，供后续对话与决策引用。"""
        try:
            await self.memory_manager.remember_experience(
                task_type="pull_request",
                input_data={"repo": repo},
                result={
                    "pr_created": bool(result.get("pr_created") or result.get("success")),
                    "pr_url": result.get("pr_url"),
                    "skipped": bool(result.get("skipped")),
                    "reason": result.get("reason") or result.get("error"),
                },
                success=bool(result.get("pr_created") or result.get("success")),
            )
        except Exception as exc:  # pragma: no cover - memory is best effort
            logger.warning(f"Failed to remember PR outcome for {repo}: {exc}")

    @staticmethod
    def _pr_quality_capabilities() -> Dict[str, Any]:
        """提交前质量闸门的当前阈值与已学到的拒绝理由数量。"""
        try:
            from ..web3_typo_hunter.core.pr_quality import _load_pr_thresholds
            from ..web3_typo_hunter.core.pr_memory import learned_rejection_reasons

            t = _load_pr_thresholds()
            return {
                "enabled": True,
                "min_typos_for_pr": t["min_typos_for_pr"],
                "min_stars_for_pr": t["min_stars_for_pr"],
                "learned_rejections": len(learned_rejection_reasons()),
                "blocks": ["too_small", "suspicious_target", "low_value_repo", "templated_copy"],
            }
        except Exception:  # pragma: no cover
            return {"enabled": False}

    @staticmethod
    def _repo_memory_capabilities() -> Dict[str, Any]:
        """分类型进度记忆 + 用户屏蔽名单的当前状态。"""
        try:
            from ..web3_typo_hunter.core.repo_progress import KINDS, attempted_repos
            from ..web3_typo_hunter.core.repo_blocklist import list_blocks

            return {
                "enabled": True,
                "tracked_kinds": list(KINDS),
                "repos_touched": len(attempted_repos()),
                "blocked_entries": len(list_blocks()),
            }
        except Exception:  # pragma: no cover
            return {"enabled": False}

    @staticmethod
    def _pr_memory_capabilities() -> Dict[str, Any]:
        """PR 记忆库的当前状态：拉黑/被拒的仓库数、模板化仓库数。"""
        try:
            from ..web3_typo_hunter.core.pr_memory import (
                rejected_repos,
                template_heavy_repos,
            )

            return {
                "enabled": True,
                "blocked_or_rejected_repos": len(rejected_repos()),
                "template_heavy_repos": len(template_heavy_repos()),
                "policy": "blocked repos never re-submitted; rejected repos quiet 30 days; "
                          "max 2 pending PRs per repo",
            }
        except Exception:  # pragma: no cover - memory is optional
            return {"enabled": False}

    # -- workflow API (LangGraph graphs) -----------------------------------

    async def run_workflow(self, task: Dict[str, Any]) -> Dict[str, Any]:
        workflow = task.get("workflow", "single_project")
        logger.info(f"Running workflow: {workflow}")
        if workflow == "single_project":
            return await self.pipeline.run_single_project(task.get("owner"), task.get("repo"), task.get("create_pr", True))
        if workflow == "bug_review":
            return await self.pipeline.run_bug_review(task.get("owner"), task.get("repo"), task.get("create_pr", True))
        if workflow == "batch_projects":
            return await self.pipeline.run_batch_projects(
                days=task.get("days", 30),
                min_stars=task.get("min_stars", 100),
                limit=task.get("limit", 5),
                create_pr=task.get("create_pr", True),
            )
        return {"success": False, "error": f"Unknown workflow type: {workflow}"}

    async def process_task(self, task: Any) -> Any:
        task_type = task.get("type")
        if task_type == "run_workflow":
            return await self.run_workflow(task)
        if task_type == "process_project":
            result = await self.run_workflow({**task, "workflow": "single_project"})
            result.setdefault("owner", task.get("owner", ""))
            result.setdefault("repo", task.get("repo", ""))
            return result
        if task_type == "bug_review":
            return await self.run_workflow({**task, "workflow": "bug_review"})
        # Step-level task types (each maps onto a TypoPipeline method).
        if task_type == "search_projects":
            return await self.pipeline.discover(
                int(task.get("days", 30) or 30),
                int(task.get("min_stars", 100) or 100),
                int(task.get("limit", 5) or 5),
            )
        if task_type == "scan_repo":
            repo_path = task.get("repo_path", "")
            if repo_path:
                return await self.pipeline.scan_path(repo_path)
            return await self.pipeline.scan(task.get("owner"), task.get("repo"))
        if task_type == "create_pr":
            return await self.pipeline.create_pr(
                task.get("owner", ""),
                task.get("repo", ""),
                task.get("repo_path", ""),
                task.get("changes") or [],
            )
        if task_type == "generate_report":
            return await self.pipeline.report(
                {"owner": task.get("owner", "project"), "repo": task.get("repo", ""), **task}
            )
        if task_type == "get_status":
            return await self.get_status()
        if task_type == "get_capabilities":
            return self.get_capabilities()
        if task_type == "translate_document":
            return await self._translate_document_task(task)
        if task_type == "find_issues":
            return await self._find_issues_task(task)
        if task_type == "batch_find_contributions":
            return await self._batch_find_contributions_task(task)
        if task_type in {"load_sku", "unload_sku", "list_skus"}:
            return await self._sku_task(task)
        logger.warning(f"Unknown task type: {task_type}")
        return {"success": False, "error": f"Unknown task type: {task_type}"}

    async def _translate_document_task(self, task: Dict[str, Any]) -> Dict[str, Any]:
        repo = task.get("repo")
        if not repo:
            return {"success": False, "error": "repo is required"}
        if not self.pipeline.translator:
            return {"success": False, "error": "Translator not initialized"}
        try:
            from ..web3_typo_hunter.utils.github_api import GitHubAPI

            return await self.pipeline.translator.translate_repo_readme(
                repo_full_name=repo,
                github_api=GitHubAPI(self.github_token),
                target_lang=task.get("target_lang", "zh"),
            )
        except Exception as exc:
            logger.error(f"Error translating document: {exc}")
            return {"success": False, "error": str(exc)}

    async def _find_issues_task(self, task: Dict[str, Any]) -> Dict[str, Any]:
        repo = task.get("repo")
        if not repo:
            return {"success": False, "error": "repo is required"}
        if not self.pipeline.issue_analyzer:
            return {"success": False, "error": "Issue analyzer not initialized"}
        try:
            issues = await self.pipeline.issue_analyzer.fetch_and_analyze_issues(
                repo_full_name=repo, limit=task.get("limit", 30)
            )
            return {"success": True, "repo": repo, "issues": issues, "count": len(issues)}
        except Exception as exc:
            logger.error(f"Error finding issues: {exc}")
            return {"success": False, "error": str(exc)}

    async def _batch_find_contributions_task(self, task: Dict[str, Any]) -> Dict[str, Any]:
        repos = task.get("repos", [])
        if not repos:
            return {"success": False, "error": "repos list is required"}
        opportunities = []
        for repo in repos:
            try:
                from ..web3_typo_hunter.utils.github_api import GitHubAPI

                repo_data = await GitHubAPI(self.github_token).get_repo(repo)
                issues = await self.pipeline.issue_analyzer.fetch_and_analyze_issues(
                    repo_full_name=repo, limit=task.get("limit", 10)
                )
                for issue in issues:
                    if issue.get("recommended"):
                        opportunities.append(
                            self.pipeline.contribution_evaluator.evaluate_contribution_opportunity(
                                repo_data=repo_data, issue=issue
                            )
                        )
            except Exception as exc:
                logger.error(f"Error processing repo {repo}: {exc}")
        ranked = self.pipeline.contribution_evaluator.rank_opportunities(opportunities)
        return {"success": True, "opportunities": ranked[:20], "total": len(ranked)}

    async def _sku_task(self, task: Dict[str, Any]) -> Dict[str, Any]:
        if not getattr(self, "sku_manager", None):
            return {"success": False, "error": "SKU manager not enabled"}
        source = task.get("type")
        if source == "list_skus":
            return {"skus": self.sku_manager.list_skus()}
        if source == "load_sku":
            try:
                if task.get("source") == "path":
                    from pathlib import Path

                    await self.sku_manager.load_sku(Path(task.get("path")))
                elif task.get("source") == "github":
                    await self.sku_manager.load_sku_from_github(
                        task.get("repo"), ref=task.get("ref", "main"), subdir=task.get("subdir")
                    )
                else:
                    return {"success": False, "error": f"Unknown source: {task.get('source')}"}
            except Exception as exc:
                return {"success": False, "error": str(exc)}
            return {"success": True, "skus": self.sku_manager.list_skus()}
        name = task.get("name")
        if not name:
            return {"success": False, "error": "name required"}
        return {"success": await self.sku_manager.unload_sku(name)}

    # -- SDK tool wiring ---------------------------------------------------

    def set_tool_runtime(self, runtime: Any) -> None:
        """
        Attach the SDK-facing runtime façade.

        Kept as an injection point so this module never imports the product
        runtime (no import cycle); the product runtime passes itself in.
        """
        self._tool_runtime = runtime

    async def register_tools(self) -> None:
        if not self._tool_runtime or not self.provider_config.allow_tools:
            return
        handlers = build_handlers(self._tool_runtime)
        sdk_tools = wrap_as_sdk_tools(TOOL_DEFINITIONS, handlers)
        self._mcp_server_config = build_mcp_server(sdk_tools)
        self._registered_tools = [d["name"] for d in TOOL_DEFINITIONS if handlers.get(d["name"])]
        logger.info(f"Registered {len(self._registered_tools)} tools onto TypoMasterAgent")

    # -- agentic chat loop -------------------------------------------------

    def _system_prompt(self) -> str:
        return (
            "You are TypoMasterAgent, an agentic coding assistant that finds and fixes typos "
            "in GitHub repositories and contributes pull requests. You own the loop: decide "
            "which tools to call, in what order, and when you are done. Prefer calling tools "
            "over narrating.\n"
            "- When the user names an owner/repo and wants work done, call run_typo_workflow.\n"
            "- When the user wants bugs found or fixed, call run_bug_review.\n"
            "- When the user gives a goal but no repo, call discover_repositories first; "
            "discovery is read-only and changing code or opening a PR requires confirmation.\n"
            "- Use scan_repository / fix_typos / create_pull_request for stepwise control.\n"
            "- Use list_capabilities when asked what you can do, execute_skill for registered "
            "skills without a dedicated tool, and call_mcp_tool for external MCP servers.\n"
            "Before submitting, every PR passes a quality gate (check_pr_quality mirrors it): "
            "changes must bundle enough typo fixes, the repo must meet a star bar, the target must "
            "not be a lock/version file or URL, and the copy must not read like a template. If a "
            "proposal fails the gate, do not submit; explain the reason instead. "
            "Learned maintainer feedback is fed back into PR copy to avoid repeating rejected styles.\n"
            "The agent also keeps a per-repository, per-kind memory (typo / bug / security / docs). "
            "Call check_repo_progress before proposing work, and honor the user's blocklist: "
            "blocked repositories are never analyzed. Beyond typos, you can review bugs and security "
            "issues and open PRs for a clear, low-risk fix.\n"
            "Before opening a pull request, a per-repository memory of earlier outcomes is "
            "checked: repositories a maintainer rejected or asked us to stop are skipped, and "
            "repositories with too many PRs still awaiting review are delayed. Do not try to "
            "work around a skip; report it to the user with the reason.\n"
            "Be concise and report exactly what the tool results say; never claim a PR was "
            "created unless create_pull_request returned a URL.\n"
            # Live checks (2026-12-27) caught the model inventing a shell tool
            # (``mcp__claude-code__Bash``) and burning its whole turn budget on
            # calls that no longer exist, which surfaced as a failed turn even
            # after the question was answered. Built-in tools really are off
            # (``tools=[]`` in build_options); say so here so the model stops
            # guessing instead of discovering it the hard way.
            "Tool policy: the only tools you can call are the MCP tools "
            f"``mcp__{MCP_SERVER_NAME}__*`` listed in this session. There is no Bash, Read, "
            "Write, Grep, Glob, or WebFetch, and no other MCP server; calling one fails. "
            "When no listed tool fits the request, answer from what you and the conversation "
            "already know, or say plainly that the request needs a capability you do not have. "
            f"Do not try ``mcp__claude-code__*`` or other server names."
        )

    async def chat_stream(
        self,
        message: str,
        conversation_history: Optional[List[Dict[str, str]]] = None,
        conversation_id: str = "",
        llm_credential: Optional[Any] = None,
    ) -> AsyncIterator[Dict[str, Any]]:
        """
        Run the agentic loop and yield canonical events:
        ``text_delta | tool_use | tool_result | message | usage | error | warning``.

        ``llm_credential`` selects the endpoint/key for *this* call. Without it
        the agent falls back to its own provider config (server credential), so
        internal callers and tests keep the old behaviour. Product chat always
        passes one, resolved per request by ``llm_credentials.resolve`` — that is
        what makes a user's own key actually drive the loop, and what marks
        which requests are metered against the platform.
        """
        normalized = (message or "").strip()
        if not normalized:
            yield {"type": "error", "message": "message is empty"}
            return

        if self.provider_config.provider != "agentic":
            yield await self._legacy_reply_event(normalized, conversation_history or [])
            return

        final_text_parts: List[str] = []
        client = None
        try:
            if llm_credential is not None:
                # One client per request: the SDK client is stateful, so
                # sharing it between concurrent users would leak context.
                client = await self._open_sdk_client(credential=llm_credential)
            elif self._sdk_client is None:
                await self._open_sdk_client()
            client = client or self._sdk_client
            # Streaming mode: query() then receive_response() until ResultMessage.
            await client.query(self._build_prompt(normalized, conversation_history or []))
            async for raw in client.receive_response():
                async for event in normalize_message(raw):
                    if event.get("type") == "message":
                        final_text_parts.append(event.get("text", ""))
                    # The CLI reports "Reached maximum number of turns (N)" as
                    # the loop's terminal ResultMessage. The user already got
                    # the answer: on a plain question this is the SDK's turn
                    # budget, not a failure, and surfacing it as an error made
                    # the JSON route 500 a reply that was actually served
                    # (prod 2026-12-27). It is downgraded to a warning for the
                    # UI; a real API error still comes through as an error.
                    if (
                        event.get("type") == "error"
                        and "maximum number of turns" in str(event.get("message", ""))
                        and final_text_parts
                    ):
                        logger.warning("agent loop hit its turn budget; reply kept")
                        event = {
                            "type": "warning",
                            "message": (
                                "本轮达到 agent 步数上限，回答可能不完整；"
                                "如需继续，再发一条消息即可。"
                            ),
                        }
                    yield event
        except Exception as exc:
            logger.exception("TypoMasterAgent loop failed")
            yield {"type": "error", "message": f"agent loop failed: {exc}"}
        finally:
            if llm_credential is not None and client is not None:
                await self._disconnect_client(client)


        if conversation_id:
            try:
                await self.add_to_conversation(role="user", content=normalized, conversation_id=conversation_id)
                if final_text_parts:
                    await self.add_to_conversation(
                        role="assistant", content="".join(final_text_parts), conversation_id=conversation_id
                    )
            except Exception as exc:  # pragma: no cover
                logger.warning(f"Failed to record conversation: {exc}")

    async def chat(
        self,
        message: str,
        conversation_history: Optional[List[Dict[str, str]]] = None,
        conversation_id: str = "",
    ) -> Dict[str, Any]:
        """Aggregate the stream into one JSON reply (legacy contract preserved)."""
        parts: List[str] = []
        async for event in self.chat_stream(message, conversation_history, conversation_id=conversation_id):
            if event.get("type") == "message":
                parts.append(event.get("text", ""))
            elif event.get("type") == "error":
                return {"success": False, "error": event.get("message", "chat failed")}
        return {
            "success": True,
            "mode": self.provider_config.provider,
            "reply": "".join(parts).strip(),
            "model": self.provider_config.model or os.getenv("ANTHROPIC_MODEL", ""),
        }

    async def collect_tool_events(self, message: str) -> List[Dict[str, Any]]:
        """Debug helper: run the loop and return only tool_use/tool_result events."""
        return [
            e async for e in self.chat_stream(message) if e.get("type") in {"tool_use", "tool_result"}
        ]

    async def _open_sdk_client(self, credential: Optional[Any] = None):
        import claude_agent_sdk as sdk

        await self.register_tools()
        sdk_config = self.provider_config.sdk_config()
        if credential is not None:
            # Rebuild the config around the per-request credential.
            sdk_config = type(sdk_config)(
                enabled=True,
                model=credential.model or sdk_config.model,
                max_turns=sdk_config.max_turns,
                allow_tools=sdk_config.allow_tools,
                permission_mode=sdk_config.permission_mode,
                api_base_url=credential.base_url,
                api_key=credential.api_key,
            )
        client = sdk.ClaudeSDKClient(
            options=build_options(
                sdk_config,
                self._system_prompt(),
                self._mcp_server_config,
            )
        )
        await client.connect()
        if credential is None:
            self._sdk_client = client
        return client

    @staticmethod
    async def _disconnect_client(client: Any) -> None:
        try:
            await client.disconnect()
        except Exception as exc:  # pragma: no cover
            logger.warning(f"Failed to close SDK client: {exc}")

    async def _close_sdk_client(self) -> None:
        client, self._sdk_client = self._sdk_client, None
        if client is None:
            return
        try:
            await client.disconnect()
        except Exception as exc:  # pragma: no cover
            logger.warning(f"Failed to close SDK client: {exc}")

    @staticmethod
    def _build_prompt(message: str, history: List[Dict[str, str]]) -> str:
        lines = []
        for item in history[-20:]:
            content = (item.get("content") or "").strip()
            if not content:
                continue
            role = "Assistant" if item.get("role") == "assistant" else "User"
            lines.append(f"{role}: {content}")
        lines.append(f"User: {message}")
        return "\n".join(lines)

    async def _legacy_reply_event(self, message: str, history: List[Dict[str, str]]) -> Dict[str, Any]:
        """Fallback when ``provider=legacy``: one aggregated message event."""
        if not self.llm_client or not getattr(self.llm_client, "is_enabled", False):
            return {"type": "message", "text": self._rule_based_reply(message)}
        prompt = f"Conversation history:\n{self._build_prompt(message, history)}\n\nUser message:\n{message}"
        try:
            result = await asyncio.to_thread(
                self.llm_client.generate_text,
                "You are TypoMasterAgent assistant. Be concise and execution-oriented.",
                prompt,
                0.2,
            )
            if result.get("success"):
                return {"type": "message", "text": result.get("text", "")}
            return {"type": "warning", "message": result.get("error", "llm failed")}
        except Exception as exc:
            return {"type": "warning", "message": str(exc)}

    @staticmethod
    def _rule_based_reply(message: str) -> str:
        msg = message.lower()
        if "capab" in msg or "能力" in msg:
            return "Use the capabilities endpoint to inspect the agent's workflows, tools and skills."
        if "run" in msg or "扫描" in msg or "执行" in msg:
            return "Name an owner/repo to run the typo workflow, or describe a goal so I can discover repositories first."
        return "LLM is not configured. Set OPENAI_API_KEY/OPENAI_BASE_URL/OPENAI_MODEL for full chat."


__all__ = [
    "TypoMasterAgent",
    "TypoPipeline",
    "AgentProviderConfig",
    "PRODUCT_TOOL_NAMES",
]
