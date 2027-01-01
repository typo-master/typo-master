"""
工作流归属记账：``workflow_tasks`` 补 ``user_id`` / ``kind``。

审计（``docs/audits/2027-01-01-product-value.md`` §6）指出：表里只有
``task_id``/``status``/时间/结果，无法按用户、按工作类型统计产出，于是
「有没有人用、用在哪里」永远答不出来。这组用例锁住三件事：

1. 迁移幂等：列已存在时不再 ALTER，旧行保持 NULL（不编造历史的归属）；
2. 写入：创建时就带上调用者的 user_id 与工作类型，能被读取接口读回；
3. 读回：历史行（两列为 NULL）如实返回 None，不猜。
"""

import pytest
from datetime import datetime
from unittest.mock import MagicMock, patch

from app.backend.storage import MySQLStorage


@pytest.fixture
def storage():
    return MySQLStorage(
        host="localhost", port=3306, user="test", password="test", database="test"
    )


@pytest.fixture
def mock_connection():
    conn = MagicMock()
    cursor = MagicMock()
    cursor.__enter__ = MagicMock(return_value=cursor)
    cursor.__exit__ = MagicMock(return_value=False)
    conn.cursor.return_value = cursor
    return conn, cursor


@pytest.fixture
def mock_connect(storage, mock_connection):
    def _connect():
        return mock_connection[0]

    with patch.object(storage, "_connect", side_effect=_connect):
        yield mock_connection[0]


class TestWorkflowAttributionMigration:
    def test_migration_adds_both_columns_once(self, mock_connection):
        """列不存在时才 ALTER，两条都补上。"""
        conn, cursor = mock_connection
        cursor.fetchall.return_value = [
            {"COLUMN_NAME": "task_id"},
            {"COLUMN_NAME": "status"},
        ]

        MySQLStorage._ensure_workflow_attribution_columns(cursor)

        statements = [c.args[0] for c in cursor.execute.call_args_list]
        alters = [s for s in statements if s.startswith("ALTER TABLE")]
        assert len(alters) == 2, statements
        assert "ADD COLUMN user_id VARCHAR(64) NULL" in alters[0]
        assert "ADD COLUMN kind VARCHAR(32) NULL" in alters[1]

    def test_migration_is_idempotent_when_columns_exist(self, mock_connection):
        """两列已在表里时一条 ALTER 都不发（重复启动不报错、不改历史行）。"""
        conn, cursor = mock_connection
        cursor.fetchall.return_value = [
            {"COLUMN_NAME": "task_id"},
            {"COLUMN_NAME": "user_id"},
            {"COLUMN_NAME": "kind"},
        ]

        MySQLStorage._ensure_workflow_attribution_columns(cursor)

        statements = [c.args[0] for c in cursor.execute.call_args_list]
        assert not [s for s in statements if s.startswith("ALTER TABLE")], statements

    def test_migration_adds_only_the_missing_column(self, mock_connection):
        """只缺 kind 时只补 kind，不动已有 user_id。"""
        conn, cursor = mock_connection
        cursor.fetchall.return_value = [
            {"COLUMN_NAME": "task_id"},
            {"COLUMN_NAME": "user_id"},
        ]

        MySQLStorage._ensure_workflow_attribution_columns(cursor)

        statements = [c.args[0] for c in cursor.execute.call_args_list]
        alters = [s for s in statements if s.startswith("ALTER TABLE")]
        assert len(alters) == 1
        assert "kind" in alters[0]
        assert "user_id" not in alters[0]


class TestWorkflowAttributionWriteRead:
    @patch("app.backend.storage.pymysql.connect")
    def test_create_persists_user_and_kind(self, mock_connect, storage, mock_connection):
        """创建带归属时，INSERT 的参数里就有 user_id 与 kind。"""
        conn, cursor = mock_connection
        mock_connect.return_value = conn

        storage.create_workflow_task(
            task_id="task-1",
            status="queued",
            created_at="2027-01-01T00:00:00",
            updated_at="2027-01-01T00:00:00",
            user_id="user-123",
            kind="typo",
        )

        sql, params = cursor.execute.call_args.args
        assert "user_id" in sql and "kind" in sql, sql
        assert "user-123" in params
        assert "typo" in params

    @patch("app.backend.storage.pymysql.connect")
    def test_create_without_attribution_keeps_nulls(self, mock_connect, storage, mock_connection):
        """不传归属时写 NULL —— 没人就是没人，不编造。"""
        conn, cursor = mock_connection
        mock_connect.return_value = conn

        storage.create_workflow_task(
            task_id="task-2",
            status="queued",
            created_at="2027-01-01T00:00:00",
            updated_at="2027-01-01T00:00:00",
        )

        _, params = cursor.execute.call_args.args
        assert params[6] is None and params[7] is None

    @patch("app.backend.storage.pymysql.connect")
    def test_get_returns_attribution(self, mock_connect, storage, mock_connection):
        """读回时把 user_id / kind 一起返回。"""
        conn, cursor = mock_connection
        mock_connect.return_value = conn
        cursor.fetchone.return_value = {
            "task_id": "task-3",
            "status": "succeeded",
            "created_at": datetime.now(),
            "updated_at": datetime.now(),
            "result_json": None,
            "error_text": None,
            "user_id": "user-123",
            "kind": "bug",
        }

        task = storage.get_workflow_task("task-3")

        assert task["user_id"] == "user-123"
        assert task["kind"] == "bug"

    @patch("app.backend.storage.pymysql.connect")
    def test_get_history_row_returns_none_attribution(self, mock_connect, storage, mock_connection):
        """历史行（列为 NULL 或旧表没这两列）读回 None，不猜。"""
        conn, cursor = mock_connection
        mock_connect.return_value = conn
        cursor.fetchone.return_value = {
            "task_id": "task-old",
            "status": "succeeded",
            "created_at": datetime.now(),
            "updated_at": datetime.now(),
            "result_json": None,
            "error_text": None,
            "user_id": None,
            "kind": None,
        }

        task = storage.get_workflow_task("task-old")

        assert task["user_id"] is None
        assert task["kind"] is None


# --------------------------------------------------------------------------- #
# API 层：创建任务时写入归属，状态接口能读回
# --------------------------------------------------------------------------- #
@pytest.mark.unit
class TestWorkflowAttributionAPI:
    def test_workflow_create_records_user_and_kind(self, client):
        """登录用户发起 analyzes 工作流 → 表里有 user_id 与 repo_analysis。"""
        response = client.post(
            "/api/v1/agent/workflows",
            json={"workflow": "single_project", "owner": "acme", "repo": "demo"},
        )
        assert response.status_code == 200
        payload = response.json()
        assert payload["user_id"] == "test-user"
        assert payload["kind"] == "repo_analysis"
        from app.backend import main as main_module

        stored = main_module._storage._workflow_tasks[payload["task_id"]]
        assert stored["user_id"] == "test-user"
        assert stored["kind"] == "repo_analysis"

    def test_workflow_kind_marks_typo_when_pr_requested(self):
        """create_pr 的工作流标成 typo；不建 PR 的一律是分析。"""
        from app.backend.main import _workflow_kind

        assert _workflow_kind("single_project", True) == "typo"
        assert _workflow_kind("batch_projects", True) == "batch"
        assert _workflow_kind("single_project", False) == "repo_analysis"
        assert _workflow_kind("something_new", True) == "analysis"

    def test_workflow_status_returns_attribution(self, client):
        """状态接口把归属原样带出；历史行（None）不猜。"""
        from app.backend import main as main_module

        main_module._storage._workflow_tasks["task-old"] = {
            "task_id": "task-old", "status": "succeeded",
            "created_at": "2026-09-15T00:00:00", "updated_at": "2026-09-15T00:00:00",
            "result": None, "error": None, "user_id": None, "kind": None,
        }
        response = client.get("/api/v1/agent/workflows/task-old")
        assert response.status_code == 200
        assert response.json()["user_id"] is None
        assert response.json()["kind"] is None
