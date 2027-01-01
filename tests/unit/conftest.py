"""
Unit testing utilities and fixtures.
"""

import pytest
from unittest.mock import MagicMock, patch


@pytest.fixture(autouse=True)
def _never_write_real_ledgers(tmp_path, monkeypatch):
    """任何单测都不得往仓库里的 data/ 写账本。

    出闸记录（``pr_quality.GATE_LOG_PATH``）挂在 ``check_candidate`` 上，而
    ``check_candidate`` 被几十条既有测试调用；没有这条守卫，跑一次测试就会把
    假候选混进真实的过闸率统计里。
    """
    try:
        from src.web3_typo_hunter.core import pr_quality
    except Exception:  # pragma: no cover - 模块不可导入时跳过
        yield
        return
    monkeypatch.setattr(pr_quality, "GATE_LOG_PATH", tmp_path / "gate_log.jsonl", raising=False)
    yield


@pytest.fixture
def mock_mysql_storage():
    """Mock MySQLStorage for unit tests."""
    storage = MagicMock()
    storage.create_conversation.return_value = None
    storage.get_conversation_messages.return_value = []
    storage.append_message.return_value = None
    storage.create_workflow_task.return_value = None
    storage.update_workflow_task.return_value = None
    storage.get_workflow_task.return_value = {
        "task_id": "test-task-1",
        "status": "queued",
        "created_at": "2024-01-01T00:00:00",
        "updated_at": "2024-01-01T00:00:00",
        "result": None,
        "error": None,
    }
    return storage


@pytest.fixture
def mock_agent_runtime():
    """Mock agent_runtime for unit tests."""
    runtime = MagicMock()
    runtime.chat.return_value = {
        "success": True,
        "reply": "Test reply",
        "mode": "skill",
    }
    runtime.execute_skill.return_value = {
        "success": True,
        "result": {"test": "data"},
    }
    runtime.run_workflow.return_value = {
        "success": True,
        "result": {"workflow": "completed"},
    }
    return runtime
