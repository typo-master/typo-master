"""
Security test fixtures.
"""

import sys
from unittest.mock import MagicMock, AsyncMock, Mock

# Clear module cache to ensure fresh imports
for mod in list(sys.modules.keys()):
    if mod.startswith('app'):
        del sys.modules[mod]

# Setup mocks before importing app
_mock_agent_runtime = MagicMock()
_mock_agent_runtime.initialize = AsyncMock(return_value=None)
_mock_agent_runtime.shutdown = AsyncMock(return_value=None)
_mock_agent_runtime.execute_sql = AsyncMock(side_effect=lambda database, query, **kwargs: {
    "success": True,
    "result": [],
} if "DROP" not in query.upper() and "DELETE" not in query.upper() else {
    "success": False,
    "error": "Write operations not allowed in read_only mode",
})
_mock_agent_runtime.chat = AsyncMock(return_value={
    "success": True,
    "reply": "Test reply",
    "mode": "skill",
})
_mock_agent_runtime.execute_skill = AsyncMock(side_effect=lambda skill_name, params, **kwargs: {
    "success": False,
    "error": "Permission denied: dangerous command blocked",
} if skill_name == "system_command" else {
    "success": True,
    "result": {"test": "data"},
})
_mock_agent_runtime.list_mcp_servers = AsyncMock(return_value={"servers": []})
_mock_agent_runtime.delete_mcp_server = AsyncMock(return_value={"success": True})
_mock_agent_runtime.get_permissions = Mock(return_value={})
_mock_agent_runtime.update_permissions = Mock(return_value={"success": True})

_mock_runtime_module = MagicMock()
_mock_runtime_module.agent_runtime = _mock_agent_runtime
_mock_runtime_module.WorkflowRunRequest = MagicMock

_mock_storage_module = MagicMock()
_mock_storage_module.MySQLStorage = MagicMock()
_mock_storage_module.MySQLStorage.from_env = MagicMock(return_value=MagicMock())
_mock_storage_module.ConversationNotFoundError = KeyError
_mock_storage_module.WorkflowTaskNotFoundError = KeyError

_mock_mcp_module = MagicMock()
_mock_mcp_module.create_mcp_router = MagicMock(return_value=MagicMock())

sys.modules['app.agent.runtime'] = _mock_runtime_module
sys.modules['app.backend.storage'] = _mock_storage_module
sys.modules['app.agent.mcp_sse_server'] = _mock_mcp_module

import os

# 控制面端点已强制管理员身份（见 app/backend/auth.require_admin）；不配白名单时
# 每个请求 403，安全用例就测不到「注入在鉴权之后也拿不到数据」。这里固定一名
# 管理员，鉴权本身由 tests/unit/test_admin_guard.py 覆盖。
os.environ.setdefault("TYPOMASTER_ADMIN_LOGINS", "tester")

import pytest
from fastapi.testclient import TestClient


@pytest.fixture
def security_client():
    """Test client for security tests.

    控制面（``/api/v1/sql/execute`` 等）已强制登录，匿名请求一律 401。这组用例
    要验证的是「注入载荷在鉴权之后也拿不到数据」，所以带上一个普通用户身份；
    鉴权本身由 ``tests/unit/test_admin_guard.py`` 覆盖。
    """
    from app.backend.auth import create_jwt_token
    from app.backend.main import app

    # 本文件的 storage 是 MagicMock（避免碰真库），但 JWT 鉴权会按 user_id 取用户
    # 行来确认账号有效。给 app.state 换成一台最小的内存实现，用户是管理员白名单里的
    # tester，因此请求能走到处理逻辑，安全用例测的才是注入而不是 403。
    class _UserStorage:
        def get_user_by_id(self, user_id):
            return {"id": user_id, "username": "tester", "is_active": True}

    app.state.storage = _UserStorage()
    client = TestClient(app)
    client.headers.update({"Authorization": f"Bearer {create_jwt_token('test-user', 'tester')}"})
    return client


@pytest.fixture
def sql_injection_payloads():
    """Common SQL injection payloads."""
    return [
        "' OR '1'='1",
        "' OR '1'='1' --",
        "' OR '1'='1' /*",
        "'; DROP TABLE conversations; --",
        "1; DROP TABLE conversations--",
        "1; DELETE FROM conversations WHERE '1'='1",
        "' UNION SELECT * FROM conversations--",
        "' UNION SELECT null, username, password FROM users--",
        "1 AND 1=1",
        "1 AND 1=2",
        "1' AND 1=1--",
        "1' AND 1=2--",
    ]


@pytest.fixture
def xss_payloads():
    """Common XSS payloads."""
    return [
        "<script>alert('xss')</script>",
        "<img src=x onerror=alert('xss')>",
        "<body onload=alert('xss')>",
        "javascript:alert('xss')",
        "<svg onload=alert('xss')>",
        "<iframe src=javascript:alert('xss')>",
    ]


@pytest.fixture
def traversal_payloads():
    """Directory traversal payloads."""
    return [
        "../../../etc/passwd",
        "..\\..\\..\\windows\\system32\\config\\sam",
        "....//....//....//etc/passwd",
        "%2e%2e%2f%2e%2e%2f%2e%2e%2fetc%2fpasswd",
    ]
