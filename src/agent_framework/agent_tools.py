"""
Tool bridge: exposes existing skill / workflow / MCP executors as SDK tools.

Each tool schema matches the Claude Agent SDK tool definition shape. Handlers
delegate to a TypeAgentRuntime instance so the agent loop can drive the same
domain logic that the legacy hard-coded router used.
"""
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


def build_handlers(runtime) -> Dict[str, ToolHandler]:
    """
    Return {tool_name: async handler} that close over a TypeAgentRuntime.

    `runtime` is the TypeAgentRuntime instance — passed in (not imported) to
    avoid a circular import with app.agent.runtime.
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
        # Trim large fields so they fit in tool_result context.
        result = dict(result)
        result.pop("scan_result", None)
        result.pop("fix_result", None)
        return result

    async def execute_skill(params: Dict[str, Any]) -> Dict[str, Any]:
        return await runtime.execute_skill(
            skill_name=params.get("skill_name", ""),
            params=params.get("params") or {},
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
        "execute_skill": execute_skill,
        "list_capabilities": list_capabilities,
        "call_mcp_tool": call_mcp_tool,
    }


def register_all(sdk_runtime, runtime) -> None:
    """Register every TOOL_DEFINITIONS entry onto a ClaudeSdkRuntime."""
    handlers = build_handlers(runtime)
    for definition in TOOL_DEFINITIONS:
        name = definition["name"]
        schema = {k: v for k, v in definition.items() if k != "name"}
        sdk_runtime.register_tool(name, schema, handlers[name])