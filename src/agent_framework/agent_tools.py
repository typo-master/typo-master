"""
Tool bridge: exposes the TypoMasterAgent capabilities as native agent tools.

The tool list mirrors what the deterministic pipeline can do, so the agentic
loop can call any step individually or run whole workflows. Handlers delegate
to a runtime façade (``app.agent.runtime.TypeAgentRuntime``); they never
import it, which keeps the dependency direction one-way.
"""
from __future__ import annotations

import json
from typing import Any, Awaitable, Callable, Dict, List

from .logger import get_logger

logger = get_logger(__name__)

# Handler signature: async (params) -> dict
ToolHandler = Callable[[Dict[str, Any]], Awaitable[Dict[str, Any]]]


TOOL_DEFINITIONS: List[Dict[str, Any]] = [
    {
        "name": "run_typo_workflow",
        "description": "Scan a GitHub repo for typos, evaluate quality, optionally fix and create a PR. Use when the user names an owner/repo to fix typos in.",
        "input_schema": {
            "type": "object",
            "properties": {
                "owner": {"type": "string", "description": "GitHub repo owner (user/org)"},
                "repo": {"type": "string", "description": "GitHub repo name"},
                "create_pr": {"type": "boolean", "default": False, "description": "Whether to open a pull request with the fixes"},
            },
            "required": ["owner", "repo"],
        },
    },
    {
        "name": "run_bug_review",
        "description": "Scan a GitHub repo for common bug patterns (DoS risks, HTTP error misclassification, unsafe conversions, etc.), evaluate severity, optionally fix and create a PR. Use when the user wants to find and fix bugs in a specific repository.",
        "input_schema": {
            "type": "object",
            "properties": {
                "owner": {"type": "string", "description": "GitHub repo owner (user/org)"},
                "repo": {"type": "string", "description": "GitHub repo name"},
                "create_pr": {"type": "boolean", "default": False, "description": "Whether to open a pull request with the fixes"},
            },
            "required": ["owner", "repo"],
        },
    },
    {
        "name": "discover_repositories",
        "description": "Discover candidate Web3 repositories for typo/contribution work. Read-only; use when the user gives a goal without naming a repo.",
        "input_schema": {
            "type": "object",
            "properties": {
                "days": {"type": "integer", "default": 30},
                "min_stars": {"type": "integer", "default": 100},
                "limit": {"type": "integer", "default": 5},
            },
            "required": [],
        },
    },
    {
        "name": "plan_github_goal",
        "description": "Turn a natural-language goal into a GitHub search plan, candidate repositories, and matching open issues or pull requests. This is read-only and requires confirmation before changes.",
        "input_schema": {
            "type": "object",
            "properties": {
                "goal": {"type": "string", "description": "The user's outcome, bug, vulnerability, or contribution goal"},
                "limit": {"type": "integer", "default": 5},
                "min_stars": {"type": "integer", "default": 0},
            },
            "required": ["goal"],
        },
    },
    {
        "name": "scan_repository",
        "description": "Scan one repository path for typos and return the per-file typo list. Read-only step before fixes.",
        "input_schema": {
            "type": "object",
            "properties": {"repo_path": {"type": "string", "description": "Local repository path"}},
            "required": ["repo_path"],
        },
    },
    {
        "name": "fix_typos",
        "description": "Apply confirmed typo fixes to files. Only comments/strings in code files and fenced-block-excluded docs are touched. Use after scan_repository.",
        "input_schema": {
            "type": "object",
            "properties": {
                "files": {
                    "type": "array",
                    "description": "Items: {file_path, typos:[{typo, correction}, ...]}",
                    "items": {"type": "object"},
                }
            },
            "required": ["files"],
        },
    },
    {
        "name": "create_pull_request",
        "description": "Submit applied fixes as a cross-fork pull request. Only call after fix_typos applied changes. Permission-gated by pr_create.",
        "input_schema": {
            "type": "object",
            "properties": {
                "owner": {"type": "string"},
                "repo": {"type": "string"},
                "repo_path": {"type": "string"},
                "changes": {"type": "array", "items": {"type": "object"}},
            },
            "required": ["owner", "repo", "repo_path"],
        },
    },
    {
        "name": "execute_skill",
        "description": "Execute a registered Typo Master skill by name (scan_typo, fix_typo, web3_find_issues, run_sql, etc.). Prefer this for any skill not covered by a dedicated tool.",
        "input_schema": {
            "type": "object",
            "properties": {
                "skill_name": {"type": "string", "description": "Registered skill name"},
                "params": {"type": "object", "description": "Skill parameters"},
            },
            "required": ["skill_name"],
        },
    },
    {
        "name": "list_capabilities",
        "description": "List the agent's current capabilities, installed skills, and MCP servers. Call this when the user asks what the agent can do.",
        "input_schema": {"type": "object", "properties": {}, "required": []},
    },
    {
        "name": "check_repo_progress",
        "description": "Show what the agent has already done on a repository, per work kind (typo / bug / security / docs). Read-only; call before proposing work so you don't repeat what was already merged or rejected.",
        "input_schema": {
            "type": "object",
            "properties": {
                "owner": {"type": "string"},
                "repo": {"type": "string"},
            },
            "required": ["owner", "repo"],
        },
    },
    {
        "name": "block_repository",
        "description": "Add a repository or organization to the user's blocklist so it is never analyzed or submitted to again. Use only when the user explicitly asks to stop touching a repo/org.",
        "input_schema": {
            "type": "object",
            "properties": {
                "target": {"type": "string", "description": "owner/repo, or owner to block the whole organization"},
                "reason": {"type": "string"},
                "days": {"type": "integer", "description": "Temporary block in days; omit for permanent"},
            },
            "required": ["target"],
        },
    },
    {
        "name": "unblock_repository",
        "description": "Remove a repository or organization from the blocklist so work can resume.",
        "input_schema": {
            "type": "object",
            "properties": {"target": {"type": "string"}},
            "required": ["target"],
        },
    },
    {
        "name": "check_pr_quality",
        "description": "Dry-run the PR quality gate for a proposed change before submitting: reports whether it would be rejected (too small, low-star repo, suspicious target, templated copy). Read-only.",
        "input_schema": {
            "type": "object",
            "properties": {
                "kind": {"type": "string", "description": "typo / bug / security / issue / translation"},
                "repo": {"type": "string", "description": "owner/repo"},
                "path": {"type": "string"},
                "typos_fixed": {"type": "integer"},
                "files_changed": {"type": "integer"},
                "changed_lines": {"type": "integer"},
                "stars": {"type": "integer"},
                "title": {"type": "string"},
                "body": {"type": "string"},
            },
            "required": ["kind", "repo"],
        },
    },
    {
        "name": "list_blocked_repositories",
        "description": "List repositories and organizations currently blocked by the user.",
        "input_schema": {"type": "object", "properties": {}, "required": []},
    },
    {
        "name": "call_mcp_tool",
        "description": "Invoke a tool on a configured MCP server. Use when the user references an external MCP server capability.",
        "input_schema": {
            "type": "object",
            "properties": {
                "server_id": {"type": "string"},
                "tool_name": {"type": "string"},
                "arguments": {"type": "object"},
            },
            "required": ["server_id", "tool_name"],
        },
    },
]


def _trim(result: Dict[str, Any], *keys: str) -> Dict[str, Any]:
    trimmed = dict(result)
    for key in keys:
        trimmed.pop(key, None)
    return trimmed


def build_handlers(runtime) -> Dict[str, ToolHandler]:
    """
    Return {tool_name: async handler} that close over a runtime façade.

    `runtime` is passed in (not imported) to avoid a circular import with
    app.agent.runtime. It must expose: run_workflow, run_bug_review(optional),
    discover_repositories(optional), plan_github_goal, execute_skill,
    get_capabilities, execute_mcp_tool, scan_repository(optional),
    fix_typos(optional), create_pull_request(optional).
    """

    async def run_typo_workflow(params: Dict[str, Any]) -> Dict[str, Any]:
        from app.agent.runtime import WorkflowRunRequest

        req = WorkflowRunRequest(
            workflow="single_project",
            owner=params.get("owner"),
            repo=params.get("repo"),
            create_pr=bool(params.get("create_pr", False)),
        )
        result = await runtime.run_workflow(req)
        return _trim(result, "scan_result", "fix_result")

    async def run_bug_review(params: Dict[str, Any]) -> Dict[str, Any]:
        handler = getattr(runtime, "run_bug_review", None)
        if handler is None:
            return await runtime.execute_skill(
                skill_name="web3_autopilot",
                params={"kinds": "issue", **params},
            )
        result = await handler(params.get("owner"), params.get("repo"), bool(params.get("create_pr", False)))
        return _trim(result, "bug_scan_result", "bug_fix_result")

    async def discover_repositories(params: Dict[str, Any]) -> Dict[str, Any]:
        handler = getattr(runtime, "discover_repositories", None)
        if handler is None:
            return await runtime.execute_skill(
                skill_name="search_trending_repos",
                params={
                    "days": int(params.get("days", 30)),
                    "min_stars": int(params.get("min_stars", 100)),
                    "limit": int(params.get("limit", 5)),
                },
            )
        return await handler(
            days=int(params.get("days", 30)),
            min_stars=int(params.get("min_stars", 100)),
            limit=int(params.get("limit", 5)),
        )

    async def plan_github_goal(params: Dict[str, Any]) -> Dict[str, Any]:
        arguments = {
            "goal": params.get("goal", ""),
            "limit": int(params.get("limit", 5)),
            "min_stars": int(params.get("min_stars", 0)),
        }
        # Keep compatibility with lightweight runtimes used by integrations
        # and tests that predate request-scoped LLM configuration.
        if isinstance(params.get("llm_config"), dict):
            arguments["llm_config"] = params["llm_config"]
        return await runtime.plan_github_goal(**arguments)

    async def scan_repository(params: Dict[str, Any]) -> Dict[str, Any]:
        handler = getattr(runtime, "scan_repository", None)
        if handler is None:
            return {"success": False, "error": "scan_repository is not available on this runtime"}
        return await handler(params.get("repo_path", ""))

    async def fix_typos(params: Dict[str, Any]) -> Dict[str, Any]:
        handler = getattr(runtime, "fix_typos", None)
        if handler is None:
            return {"success": False, "error": "fix_typos is not available on this runtime"}
        return await handler(params.get("files") or [])

    async def create_pull_request(params: Dict[str, Any]) -> Dict[str, Any]:
        handler = getattr(runtime, "create_pull_request", None)
        if handler is None:
            return {"success": False, "error": "create_pull_request is not available on this runtime"}
        return await handler(
            params.get("owner", ""),
            params.get("repo", ""),
            params.get("repo_path", ""),
            params.get("changes") or [],
        )

    async def check_repo_progress(params: Dict[str, Any]) -> Dict[str, Any]:
        from src.web3_typo_hunter.core.repo_progress import repo_progress

        owner, repo = params.get("owner", ""), params.get("repo", "")
        if not owner or not repo:
            return {"success": False, "error": "owner and repo are required"}
        return {"success": True, **repo_progress(f"{owner}/{repo}")}

    async def block_repository(params: Dict[str, Any]) -> Dict[str, Any]:
        from src.web3_typo_hunter.core.repo_blocklist import block

        return {"success": True, "entry": block(
            params.get("target", ""),
            reason=params.get("reason"),
            days=params.get("days"),
        )}

    async def unblock_repository(params: Dict[str, Any]) -> Dict[str, Any]:
        from src.web3_typo_hunter.core.repo_blocklist import unblock

        return {"success": True, "removed": unblock(params.get("target", ""))}

    async def check_pr_quality(params: Dict[str, Any]) -> Dict[str, Any]:
        from src.web3_typo_hunter.core.pr_quality import check_candidate

        verdict = check_candidate(
            kind=str(params.get("kind", "typo")),
            repo=str(params.get("repo", "")),
            path=str(params.get("path", "")),
            typos_fixed=int(params.get("typos_fixed", 0) or 0),
            files_changed=int(params.get("files_changed", 0) or 0),
            changed_lines=int(params.get("changed_lines", 0) or 0),
            stars=params.get("stars"),
            title=str(params.get("title", "")),
            body=str(params.get("body", "")),
        )
        return {"success": True, **verdict.as_dict()}

    async def list_blocked_repositories(_: Dict[str, Any]) -> Dict[str, Any]:
        from src.web3_typo_hunter.core.repo_blocklist import list_blocks

        entries = list_blocks()
        return {"success": True, "count": len(entries), "blocks": entries}

    async def execute_skill(params: Dict[str, Any]) -> Dict[str, Any]:
        # Inside a chat the runtime inherits its user/ledger from the request's
        # ContextVars; a skill started on its own must name them explicitly.
        extra: Dict[str, Any] = {}
        if params.get("llm_user_id"):
            extra["llm_user_id"] = str(params["llm_user_id"])
        return await runtime.execute_skill(
            skill_name=params.get("skill_name", ""),
            params=params.get("params") or {},
            conversation_id=params.get("conversation_id", ""),
            **extra,
        )

    async def list_capabilities(_: Dict[str, Any]) -> Dict[str, Any]:
        return await runtime.get_capabilities()

    async def call_mcp_tool(params: Dict[str, Any]) -> Dict[str, Any]:
        return await runtime.execute_mcp_tool(
            server_id=params.get("server_id", ""),
            tool_name=params.get("tool_name", ""),
            arguments=params.get("arguments") or {},
        )

    return {
        "run_typo_workflow": run_typo_workflow,
        "run_bug_review": run_bug_review,
        "discover_repositories": discover_repositories,
        "plan_github_goal": plan_github_goal,
        "scan_repository": scan_repository,
        "fix_typos": fix_typos,
        "create_pull_request": create_pull_request,
        "execute_skill": execute_skill,
        "list_capabilities": list_capabilities,
        "call_mcp_tool": call_mcp_tool,
        "check_repo_progress": check_repo_progress,
        "block_repository": block_repository,
        "unblock_repository": unblock_repository,
        "list_blocked_repositories": list_blocked_repositories,
        "check_pr_quality": check_pr_quality,
    }


def _wrap_single_tool(name: str, schema: Dict[str, Any], handler: ToolHandler):
    """Wrap one handler with sdk.tool() so it can join an SDK MCP server."""
    import claude_agent_sdk as sdk

    @sdk.tool(  # type: ignore[misc]
        name=name,
        description=schema.get("description", ""),
        input_schema=schema.get("input_schema", {}),
    )
    async def _wrapped(params: Dict[str, Any], _handler=handler) -> Dict[str, Any]:  # noqa: ANN001
        try:
            result = await _handler(params or {})
        except Exception as exc:  # surface failures as data to the agent
            logger.exception("tool %s failed", name)
            return {"content": [{"type": "text", "text": json.dumps({"success": False, "error": str(exc)}, ensure_ascii=False)}]}
        return {"content": [{"type": "text", "text": json.dumps(result, ensure_ascii=False, default=str)}]}

    return _wrapped


def wrap_as_sdk_tools(
    definitions: List[Dict[str, Any]], handlers: Dict[str, ToolHandler]
) -> List[Any]:
    """Wrap every definition as an SDK MCP tool (skipping handlers not provided)."""
    tools = []
    for definition in definitions:
        name = definition["name"]
        handler = handlers.get(name)
        if handler is None:
            continue
        tools.append(_wrap_single_tool(name, definition, handler))
    return tools


def build_sdk_tools(runtime) -> List[Any]:
    """Build the full set of SDK MCP tools for a runtime façade."""
    return wrap_as_sdk_tools(TOOL_DEFINITIONS, build_handlers(runtime))


def register_all(sdk_runtime, runtime) -> None:
    """Register every TOOL_DEFINITIONS entry onto a ClaudeSdkRuntime."""
    handlers = build_handlers(runtime)
    for definition in TOOL_DEFINITIONS:
        name = definition["name"]
        handler = handlers.get(name)
        if handler is None:
            continue
        schema = {k: v for k, v in definition.items() if k != "name"}
        sdk_runtime.register_tool(name, schema, handler)
