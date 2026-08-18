import pytest

from src.agent_framework.agent_tools import TOOL_DEFINITIONS, build_handlers, register_all
from src.agent_framework.claude_sdk_runtime import ClaudeSdkRuntime, ClaudeSdkConfig


class FakeRuntime:
    def __init__(self):
        self.calls = []

    async def run_workflow(self, req):
        self.calls.append(("run_workflow", req.owner, req.repo, req.create_pr))
        return {"success": True, "typos_found": 3, "typos_fixed": 3, "scan_result": {"big": "data"}}

    async def execute_skill(self, skill_name, params, **kw):
        self.calls.append(("execute_skill", skill_name, params))
        return {"success": True, "mode": "skill", "result": {"ok": True}}

    async def get_capabilities(self):
        return {"success": True, "framework": "LangGraph"}

    async def execute_mcp_tool(self, server_id, tool_name, arguments=None):
        self.calls.append(("execute_mcp_tool", server_id, tool_name, arguments))
        return {"success": True, "result": {"echo": arguments}}


@pytest.mark.unit
def test_tool_definitions_have_required_fields():
    assert len(TOOL_DEFINITIONS) == 4
    for d in TOOL_DEFINITIONS:
        assert d["name"]
        assert "description" in d
        assert "input_schema" in d
        assert d["input_schema"]["type"] == "object"


@pytest.mark.unit
async def test_run_typo_workflow_trims_large_fields():
    fake = FakeRuntime()
    handlers = build_handlers(fake)
    result = await handlers["run_typo_workflow"]({"owner": "o", "repo": "r", "create_pr": True})
    assert result["success"] is True
    assert "scan_result" not in result  # trimmed
    assert fake.calls[0] == ("run_workflow", "o", "r", True)


@pytest.mark.unit
async def test_execute_skill_handler_delegates_params():
    fake = FakeRuntime()
    handlers = build_handlers(fake)
    result = await handlers["execute_skill"]({"skill_name": "scan_typo", "params": {"owner": "o", "repo": "r"}})
    assert result["success"] is True
    assert fake.calls[0] == ("execute_skill", "scan_typo", {"owner": "o", "repo": "r"})


@pytest.mark.unit
def test_register_all_registers_every_definition():
    sdk = ClaudeSdkRuntime(ClaudeSdkConfig(enabled=True))
    register_all(sdk, FakeRuntime())
    registered = {t["name"] for t in sdk._tools}
    assert registered == {d["name"] for d in TOOL_DEFINITIONS}
    assert set(sdk._tool_handlers.keys()) == registered