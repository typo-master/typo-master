"""
MySQL-backed storage for backend conversation and workflow state.
"""

import json
import os
import re
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

import pymysql
from pymysql.cursors import DictCursor


class ConversationNotFoundError(KeyError):
    """Raised when conversation does not exist."""


class WorkflowTaskNotFoundError(KeyError):
    """Raised when workflow task does not exist."""


class MySQLStorage:
    _IDENTIFIER_RE = re.compile(r"^[A-Za-z0-9_]+$")

    def __init__(
        self,
        host: str,
        port: int,
        user: str,
        password: str,
        database: str,
    ) -> None:
        if not self._IDENTIFIER_RE.fullmatch(database):
            raise ValueError("MYSQL_DATABASE contains unsupported characters")

        self.host = host
        self.port = port
        self.user = user
        self.password = password
        self.database = database

    @classmethod
    def from_env(cls) -> "MySQLStorage":
        return cls(
            host=os.getenv("MYSQL_HOST", "127.0.0.1"),
            port=int(os.getenv("MYSQL_PORT", "3306")),
            user=os.getenv("MYSQL_USER", "root"),
            password=os.getenv("MYSQL_PASSWORD", "nopasswd"),
            database=os.getenv("MYSQL_DATABASE", "typomaster"),
        )

    def _connect(self, include_database: bool = True) -> pymysql.connections.Connection:
        kwargs: Dict[str, Any] = {
            "host": self.host,
            "port": self.port,
            "user": self.user,
            "password": self.password,
            "charset": "utf8mb4",
            "cursorclass": DictCursor,
            "autocommit": False,
        }
        if include_database:
            kwargs["database"] = self.database
        return pymysql.connect(**kwargs)

    def initialize(self) -> None:
        conn = self._connect(include_database=False)
        try:
            with conn.cursor() as cursor:
                cursor.execute(
                    f"CREATE DATABASE IF NOT EXISTS `{self.database}` "
                    "CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci"
                )
            conn.commit()
        finally:
            conn.close()

        conn = self._connect(include_database=True)
        try:
            with conn.cursor() as cursor:
                cursor.execute(
                    """
                    CREATE TABLE IF NOT EXISTS conversations (
                      conversation_id VARCHAR(64) NOT NULL PRIMARY KEY,
                      created_at DATETIME(6) NOT NULL,
                      INDEX idx_conversations_created_at (created_at)
                    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
                    """
                )
                cursor.execute(
                    """
                    CREATE TABLE IF NOT EXISTS conversation_messages (
                      id BIGINT NOT NULL AUTO_INCREMENT PRIMARY KEY,
                      conversation_id VARCHAR(64) NOT NULL,
                      role VARCHAR(16) NOT NULL,
                      content LONGTEXT NOT NULL,
                      created_at DATETIME(6) NOT NULL,
                      INDEX idx_messages_conversation_created (conversation_id, id),
                      CONSTRAINT fk_messages_conversation
                        FOREIGN KEY (conversation_id)
                        REFERENCES conversations(conversation_id)
                        ON DELETE CASCADE
                    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
                    """
                )
                cursor.execute(
                    """
                    CREATE TABLE IF NOT EXISTS workflow_tasks (
                      task_id VARCHAR(64) NOT NULL PRIMARY KEY,
                      status VARCHAR(32) NOT NULL,
                      created_at DATETIME(6) NOT NULL,
                      updated_at DATETIME(6) NOT NULL,
                      result_json LONGTEXT NULL,
                      error_text LONGTEXT NULL,
                      user_id VARCHAR(64) NULL,
                      kind VARCHAR(32) NULL,
                      INDEX idx_workflow_tasks_updated_at (updated_at),
                      INDEX idx_workflow_tasks_user (user_id),
                      INDEX idx_workflow_tasks_kind (kind)
                    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
                    """
                )
                self._ensure_workflow_attribution_columns(cursor)
                cursor.execute(
                    """
                    CREATE TABLE IF NOT EXISTS users (
                      user_id VARCHAR(64) NOT NULL PRIMARY KEY,
                      github_id BIGINT NOT NULL UNIQUE,
                      username VARCHAR(128) NOT NULL,
                      display_name VARCHAR(256) NOT NULL,
                      avatar_url VARCHAR(512) NOT NULL DEFAULT '',
                      email VARCHAR(256) NULL,
                      bio TEXT NULL,
                      created_at DATETIME(6) NOT NULL,
                      last_login_at DATETIME(6) NOT NULL,
                      is_active TINYINT(1) NOT NULL DEFAULT 1,
                      github_token_encrypted TEXT NULL,
                      github_scopes VARCHAR(512) NOT NULL DEFAULT '',
                      INDEX idx_users_github_id (github_id),
                      INDEX idx_users_username (username)
                    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
                    """
                )
                self._ensure_user_token_columns(cursor)
                cursor.execute(
                    """
                    CREATE TABLE IF NOT EXISTS github_accounts (
                      account_id VARCHAR(64) NOT NULL PRIMARY KEY,
                      user_id VARCHAR(64) NOT NULL,
                      github_id BIGINT NOT NULL,
                      username VARCHAR(128) NOT NULL,
                      display_name VARCHAR(256) NOT NULL DEFAULT '',
                      avatar_url VARCHAR(512) NOT NULL DEFAULT '',
                      token_encrypted TEXT NULL,
                      scopes VARCHAR(512) NOT NULL DEFAULT '',
                      credential_type VARCHAR(32) NOT NULL DEFAULT 'oauth_app',
                      credential_level VARCHAR(32) NOT NULL DEFAULT 'broad',
                      refresh_token_encrypted TEXT NULL,
                      token_expires_at DATETIME(6) NULL,
                      is_primary TINYINT(1) NOT NULL DEFAULT 0,
                      created_at DATETIME(6) NOT NULL,
                      last_used_at DATETIME(6) NULL,
                      UNIQUE KEY uniq_user_github (user_id, github_id),
                      UNIQUE KEY uniq_github_id (github_id),
                      INDEX idx_accounts_user (user_id)
                    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
                    """
                )
                self._ensure_account_credential_columns(cursor)
                self._ensure_active_account_column(cursor)
                cursor.execute(
                    """
                    CREATE TABLE IF NOT EXISTS llm_usage (
                      id BIGINT NOT NULL AUTO_INCREMENT PRIMARY KEY,
                      user_id VARCHAR(64) NULL,
                      conversation_id VARCHAR(64) NULL,
                      source VARCHAR(16) NOT NULL,
                      model VARCHAR(128) NOT NULL,
                      input_tokens BIGINT NOT NULL DEFAULT 0,
                      output_tokens BIGINT NOT NULL DEFAULT 0,
                      total_tokens BIGINT NOT NULL DEFAULT 0,
                      amount_usd DECIMAL(14,8) NULL,
                      key_fingerprint VARCHAR(64) NOT NULL DEFAULT '',
                      created_at DATETIME(6) NOT NULL,
                      INDEX idx_llm_usage_user_created (user_id, created_at),
                      INDEX idx_llm_usage_created (created_at)
                    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
                    """
                )
                cursor.execute(
                    """
                    CREATE TABLE IF NOT EXISTS sandbox_workspaces (
                      workspace_id VARCHAR(64) NOT NULL PRIMARY KEY,
                      user_id VARCHAR(64) NOT NULL,
                      name VARCHAR(128) NOT NULL DEFAULT '',
                      status VARCHAR(16) NOT NULL,
                      job_id VARCHAR(64) NOT NULL DEFAULT '',
                      worker_id VARCHAR(128) NULL,
                      file_count INT NOT NULL DEFAULT 0,
                      command TEXT NULL,
                      timeout DOUBLE NOT NULL DEFAULT 300,
                      cancel_requested TINYINT(1) NOT NULL DEFAULT 0,
                      result_json LONGTEXT NULL,
                      error_text TEXT NULL,
                      created_at DATETIME(6) NOT NULL,
                      updated_at DATETIME(6) NOT NULL,
                      INDEX idx_workspaces_user_updated (user_id, updated_at),
                      INDEX idx_workspaces_status (status)
                    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
                    """
                )
            conn.commit()
        finally:
            conn.close()

    @staticmethod
    def _ensure_account_credential_columns(cursor) -> None:
        """Add credential-type / granularity / refresh columns to github_accounts."""
        cursor.execute(
            "SELECT COLUMN_NAME FROM information_schema.COLUMNS "
            "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'github_accounts'"
        )
        existing = {row["COLUMN_NAME"] for row in cursor.fetchall()}
        additions = {
            "credential_type": "VARCHAR(32) NOT NULL DEFAULT 'oauth_app'",
            "credential_level": "VARCHAR(32) NOT NULL DEFAULT 'broad'",
            "refresh_token_encrypted": "TEXT NULL",
            "token_expires_at": "DATETIME(6) NULL",
        }
        for column, ddl in additions.items():
            if column not in existing:
                cursor.execute(f"ALTER TABLE github_accounts ADD COLUMN {column} {ddl}")

    @staticmethod
    def _ensure_workflow_attribution_columns(cursor) -> None:
        """补 ``workflow_tasks.user_id`` / ``kind``（幂等）。

        审计 2027-01-01 §6：表里没有归属列，产出无法按用户或工作类型统计。
        两列都**可空且不回填**——历史行就是没人、类型未知，编造归属比缺列更糟。
        """
        cursor.execute(
            "SELECT COLUMN_NAME FROM information_schema.COLUMNS "
            "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'workflow_tasks'"
        )
        existing = {row["COLUMN_NAME"] for row in cursor.fetchall()}
        for column, ddl in (("user_id", "VARCHAR(64) NULL"), ("kind", "VARCHAR(32) NULL")):
            if column not in existing:
                cursor.execute(f"ALTER TABLE workflow_tasks ADD COLUMN {column} {ddl}")

    @staticmethod
    def _ensure_active_account_column(cursor) -> None:
        """users.active_github_account_id — which bound GitHub account to use."""
        cursor.execute(
            "SELECT COLUMN_NAME FROM information_schema.COLUMNS "
            "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'users'"
        )
        existing = {row["COLUMN_NAME"] for row in cursor.fetchall()}
        if "active_github_account_id" not in existing:
            cursor.execute(
                "ALTER TABLE users ADD COLUMN active_github_account_id VARCHAR(64) NULL"
            )

    @staticmethod
    def _ensure_user_token_columns(cursor) -> None:
        """Add the encrypted-token columns to an existing users table (idempotent)."""
        cursor.execute(
            "SELECT COLUMN_NAME FROM information_schema.COLUMNS "
            "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'users'"
        )
        existing = {row["COLUMN_NAME"] for row in cursor.fetchall()}
        if "github_token_encrypted" not in existing:
            cursor.execute("ALTER TABLE users ADD COLUMN github_token_encrypted TEXT NULL")
        if "github_scopes" not in existing:
            cursor.execute(
                "ALTER TABLE users ADD COLUMN github_scopes VARCHAR(512) NOT NULL DEFAULT ''"
            )

    def _ensure_llm_quota_table(self, cursor) -> None:
        cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS llm_quota_ledger (
              user_id VARCHAR(64) NOT NULL,
              period VARCHAR(7) NOT NULL,
              granted_tokens BIGINT NOT NULL DEFAULT 0,
              used_tokens BIGINT NOT NULL DEFAULT 0,
              updated_at DATETIME(6) NOT NULL,
              PRIMARY KEY (user_id, period)
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
            """
        )

    def reserve_llm_quota(
        self, user_id: str, period: str, tokens: int, grant: int = 0
    ) -> bool:
        """Spend ``tokens`` of this user's free platform allowance atomically.

        Returns False when the allowance is gone, so the caller refuses the
        request *before* spending the platform's money. The grant is created on
        first use (``INSERT ... ON DUPLICATE KEY UPDATE granted_tokens=granted_tokens``
        never re-grants), and the spend is a single conditional UPDATE, so two
        concurrent requests cannot both spend the last tokens.
        """
        tokens = max(0, int(tokens or 0))
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        conn = self._connect()
        try:
            with conn.cursor() as cursor:
                self._ensure_llm_quota_table(cursor)
                cursor.execute(
                    """
                    INSERT INTO llm_quota_ledger
                      (user_id, period, granted_tokens, used_tokens, updated_at)
                    VALUES (%s, %s, %s, %s, %s)
                    ON DUPLICATE KEY UPDATE granted_tokens = granted_tokens
                    """,
                    (user_id, period, max(0, int(grant or 0)), 0, now),
                )
                cursor.execute(
                    """
                    UPDATE llm_quota_ledger
                    SET used_tokens = used_tokens + %s, updated_at = %s
                    WHERE user_id = %s AND period = %s
                      AND used_tokens + %s <= granted_tokens
                    """,
                    (tokens, now, user_id, period, tokens),
                )
                reserved = int(cursor.rowcount or 0) > 0
            conn.commit()
            return reserved
        finally:
            conn.close()

    def get_llm_quota(self, user_id: str, period: str, grant: int = 0) -> Dict[str, Any]:
        """The allowance row for this period, creating the grant if absent."""
        conn = self._connect()
        try:
            with conn.cursor() as cursor:
                self._ensure_llm_quota_table(cursor)
                cursor.execute(
                    """
                    INSERT INTO llm_quota_ledger
                      (user_id, period, granted_tokens, used_tokens, updated_at)
                    VALUES (%s, %s, %s, %s, %s)
                    ON DUPLICATE KEY UPDATE granted_tokens = granted_tokens
                    """,
                    (
                        user_id,
                        period,
                        max(0, int(grant or 0)),
                        0,
                        datetime.now(timezone.utc).replace(tzinfo=None),
                    ),
                )
                cursor.execute(
                    "SELECT granted_tokens, used_tokens FROM llm_quota_ledger "
                    "WHERE user_id = %s AND period = %s",
                    (user_id, period),
                )
                row = cursor.fetchone() or {}
            conn.commit()
            return {
                "granted": int(row.get("granted_tokens") or 0),
                "used": int(row.get("used_tokens") or 0),
            }
        finally:
            conn.close()

    def add_llm_quota_usage(self, user_id: str, period: str, tokens: int) -> int:
        """Record already-served usage beyond the gate's single-token claim."""
        tokens = max(0, int(tokens or 0))
        if not tokens:
            return 0
        conn = self._connect()
        try:
            with conn.cursor() as cursor:
                self._ensure_llm_quota_table(cursor)
                cursor.execute(
                    """
                    UPDATE llm_quota_ledger
                    SET used_tokens = used_tokens + %s, updated_at = %s
                    WHERE user_id = %s AND period = %s
                    """,
                    (tokens, datetime.now(timezone.utc).replace(tzinfo=None), user_id, period),
                )
                changed = int(cursor.rowcount or 0)
            conn.commit()
            return changed
        finally:
            conn.close()

    def record_llm_usage(self, record: Dict[str, Any]) -> int:
        """Persist one metered platform LLM call. Returns the new row id."""
        if not record.get("platform_funded"):
            # BYOK calls are paid at the user's own provider; nothing to bill.
            return 0
        conn = self._connect()
        try:
            with conn.cursor() as cursor:
                cursor.execute(
                    """
                    INSERT INTO llm_usage (
                      user_id, conversation_id, source, model,
                      input_tokens, output_tokens, total_tokens,
                      amount_usd, key_fingerprint, created_at
                    ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                    """,
                    (
                        record.get("user_id"),
                        record.get("conversation_id") or None,
                        str(record.get("source") or "platform"),
                        str(record.get("model") or ""),
                        int(record.get("input_tokens") or 0),
                        int(record.get("output_tokens") or 0),
                        int(record.get("total_tokens") or 0),
                        record.get("amount_usd"),
                        str(record.get("key_fingerprint") or ""),
                        datetime.now(timezone.utc).replace(tzinfo=None),
                    ),
                )
                row_id = cursor.lastrowid
            conn.commit()
            return int(row_id or 0)
        finally:
            conn.close()

    def llm_usage_summary(self, user_id: str, since: Optional[str] = None) -> Dict[str, Any]:
        """Aggregate a user's platform LLM usage, optionally since a timestamp."""
        conn = self._connect()
        try:
            with conn.cursor() as cursor:
                sql = (
                    "SELECT COUNT(*) AS calls, "
                    "COALESCE(SUM(input_tokens),0) AS input_tokens, "
                    "COALESCE(SUM(output_tokens),0) AS output_tokens, "
                    "COALESCE(SUM(total_tokens),0) AS total_tokens, "
                    "COALESCE(SUM(amount_usd),0) AS amount_usd "
                    "FROM llm_usage WHERE user_id=%s"
                )
                params: List[Any] = [user_id]
                if since:
                    sql += " AND created_at >= %s"
                    params.append(self._iso_to_mysql_datetime(since))
                cursor.execute(sql, tuple(params))
                row = cursor.fetchone() or {}
            return {
                "calls": int(row.get("calls") or 0),
                "input_tokens": int(row.get("input_tokens") or 0),
                "output_tokens": int(row.get("output_tokens") or 0),
                "total_tokens": int(row.get("total_tokens") or 0),
                "amount_usd": float(row.get("amount_usd") or 0),
            }
        finally:
            conn.close()

    def create_conversation(self, conversation_id: str, created_at: str) -> None:
        conn = self._connect()
        try:
            with conn.cursor() as cursor:
                cursor.execute(
                    """
                    INSERT INTO conversations (conversation_id, created_at)
                    VALUES (%s, %s)
                    """,
                    (conversation_id, self._iso_to_mysql_datetime(created_at)),
                )
            conn.commit()
        finally:
            conn.close()

    def get_conversation_messages(self, conversation_id: str) -> Optional[List[Dict[str, Any]]]:
        conn = self._connect()
        try:
            with conn.cursor() as cursor:
                cursor.execute(
                    """
                    SELECT conversation_id
                    FROM conversations
                    WHERE conversation_id = %s
                    LIMIT 1
                    """,
                    (conversation_id,),
                )
                if cursor.fetchone() is None:
                    return None

                cursor.execute(
                    """
                    SELECT role, content, created_at
                    FROM conversation_messages
                    WHERE conversation_id = %s
                    ORDER BY id ASC
                    """,
                    (conversation_id,),
                )
                rows = cursor.fetchall()
                return [
                    {
                        "role": str(row["role"]),
                        "content": str(row["content"]),
                        "created_at": self._mysql_datetime_to_iso(row["created_at"]),
                    }
                    for row in rows
                ]
        finally:
            conn.close()

    def append_message(
        self,
        conversation_id: str,
        role: str,
        content: str,
        created_at: str,
    ) -> None:
        conn = self._connect()
        try:
            with conn.cursor() as cursor:
                cursor.execute(
                    """
                    INSERT INTO conversation_messages (conversation_id, role, content, created_at)
                    VALUES (%s, %s, %s, %s)
                    """,
                    (
                        conversation_id,
                        role,
                        content,
                        self._iso_to_mysql_datetime(created_at),
                    ),
                )
            conn.commit()
        except pymysql.err.IntegrityError as exc:
            conn.rollback()
            raise ConversationNotFoundError(f"conversation not found: {conversation_id}") from exc
        finally:
            conn.close()

    def create_workflow_task(
        self,
        task_id: str,
        status: str,
        created_at: str,
        updated_at: str,
        result: Optional[Dict[str, Any]] = None,
        error: Optional[str] = None,
        user_id: Optional[str] = None,
        kind: Optional[str] = None,
    ) -> None:
        conn = self._connect()
        try:
            with conn.cursor() as cursor:
                cursor.execute(
                    """
                    INSERT INTO workflow_tasks (
                      task_id, status, created_at, updated_at, result_json, error_text,
                      user_id, kind
                    )
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                    """,
                    (
                        task_id,
                        status,
                        self._iso_to_mysql_datetime(created_at),
                        self._iso_to_mysql_datetime(updated_at),
                        self._dump_json(result),
                        error,
                        (user_id or None),
                        (kind or None),
                    ),
                )
            conn.commit()
        finally:
            conn.close()

    def update_workflow_task(
        self,
        task_id: str,
        status: str,
        updated_at: str,
        result: Optional[Dict[str, Any]] = None,
        error: Optional[str] = None,
    ) -> None:
        conn = self._connect()
        try:
            with conn.cursor() as cursor:
                cursor.execute(
                    """
                    UPDATE workflow_tasks
                    SET status = %s,
                        updated_at = %s,
                        result_json = %s,
                        error_text = %s
                    WHERE task_id = %s
                    """,
                    (
                        status,
                        self._iso_to_mysql_datetime(updated_at),
                        self._dump_json(result),
                        error,
                        task_id,
                    ),
                )
                if cursor.rowcount == 0:
                    raise WorkflowTaskNotFoundError(f"task not found: {task_id}")
            conn.commit()
        finally:
            conn.close()

    def get_workflow_task(self, task_id: str) -> Optional[Dict[str, Any]]:
        conn = self._connect()
        try:
            with conn.cursor() as cursor:
                cursor.execute(
                    """
                    SELECT task_id, status, created_at, updated_at, result_json, error_text,
                           user_id, kind
                    FROM workflow_tasks
                    WHERE task_id = %s
                    LIMIT 1
                    """,
                    (task_id,),
                )
                row = cursor.fetchone()
                if row is None:
                    return None

                return {
                    "task_id": str(row["task_id"]),
                    "status": str(row["status"]),
                    "created_at": self._mysql_datetime_to_iso(row["created_at"]),
                    "updated_at": self._mysql_datetime_to_iso(row["updated_at"]),
                    "result": self._load_json(row.get("result_json")),
                    "error": row.get("error_text"),
                    # 归属列：历史行 / 旧表没有这两列时为 None，如实留空。
                    "user_id": row.get("user_id"),
                    "kind": row.get("kind"),
                }
        finally:
            conn.close()

    # -- sandbox workspaces ------------------------------------------------ #
    _WORKSPACE_COLUMNS = (
        "workspace_id, user_id, name, status, job_id, worker_id, file_count, "
        "command, timeout, cancel_requested, result_json, error_text, "
        "created_at, updated_at"
    )

    def _workspace_row(self, row: Dict[str, Any]) -> Dict[str, Any]:
        out = dict(row)
        out["created_at"] = self._mysql_datetime_to_iso(row["created_at"])
        out["updated_at"] = self._mysql_datetime_to_iso(row["updated_at"])
        out["cancel_requested"] = bool(row.get("cancel_requested"))
        out["file_count"] = int(row.get("file_count") or 0)
        out["timeout"] = float(row.get("timeout") or 0)
        return out

    def save_workspace(self, workspace: Dict[str, Any]) -> None:
        """Insert or update one workspace row (upsert on workspace_id)."""
        conn = self._connect()
        try:
            with conn.cursor() as cursor:
                cursor.execute(
                    """
                    INSERT INTO sandbox_workspaces (
                      workspace_id, user_id, name, status, job_id, worker_id,
                      file_count, command, timeout, cancel_requested, result_json,
                      error_text, created_at, updated_at
                    ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                    ON DUPLICATE KEY UPDATE
                      name = VALUES(name), status = VALUES(status),
                      job_id = VALUES(job_id), worker_id = VALUES(worker_id),
                      file_count = VALUES(file_count), command = VALUES(command),
                      timeout = VALUES(timeout),
                      cancel_requested = VALUES(cancel_requested),
                      result_json = VALUES(result_json),
                      error_text = VALUES(error_text),
                      updated_at = VALUES(updated_at)
                    """,
                    (
                        workspace["workspace_id"],
                        workspace["user_id"],
                        workspace.get("name") or "",
                        workspace.get("status") or "created",
                        workspace.get("job_id") or "",
                        workspace.get("worker_id"),
                        int(workspace.get("file_count") or 0),
                        workspace.get("command") or "",
                        float(workspace.get("timeout") or 300),
                        bool(workspace.get("cancel_requested")),
                        self._dump_json(workspace.get("result")),
                        workspace.get("error"),
                        self._iso_to_mysql_datetime(workspace["created_at"]),
                        self._iso_to_mysql_datetime(workspace["updated_at"]),
                    ),
                )
            conn.commit()
        finally:
            conn.close()

    def get_workspace(self, workspace_id: str) -> Optional[Dict[str, Any]]:
        conn = self._connect()
        try:
            with conn.cursor() as cursor:
                cursor.execute(
                    f"SELECT {self._WORKSPACE_COLUMNS} FROM sandbox_workspaces "
                    "WHERE workspace_id = %s LIMIT 1",
                    (workspace_id,),
                )
                row = cursor.fetchone()
                return self._workspace_row(row) if row else None
        finally:
            conn.close()

    def list_workspaces(self, user_id: str, limit: int = 50) -> List[Dict[str, Any]]:
        conn = self._connect()
        try:
            with conn.cursor() as cursor:
                cursor.execute(
                    f"SELECT {self._WORKSPACE_COLUMNS} FROM sandbox_workspaces "
                    "WHERE user_id = %s ORDER BY updated_at DESC LIMIT %s",
                    (user_id, int(limit)),
                )
                return [self._workspace_row(row) for row in cursor.fetchall()]
        finally:
            conn.close()

    def list_workspaces_by_status(self, statuses: List[str]) -> List[Dict[str, Any]]:
        if not statuses:
            return []
        placeholders = ",".join(["%s"] * len(statuses))
        conn = self._connect()
        try:
            with conn.cursor() as cursor:
                cursor.execute(
                    f"SELECT {self._WORKSPACE_COLUMNS} FROM sandbox_workspaces "
                    f"WHERE status IN ({placeholders}) ORDER BY updated_at ASC LIMIT 500",
                    tuple(statuses),
                )
                return [self._workspace_row(row) for row in cursor.fetchall()]
        finally:
            conn.close()

    def count_user_workspaces(self, user_id: str,
                              statuses: Optional[List[str]] = None) -> int:
        """How many workspace rows this user owns (optionally by status).

        Used by the API's per-user quota: without it one logged-in account can
        fill the shared staging disk (8 MB per upload) and the worker queue.
        """
        conn = self._connect()
        try:
            with conn.cursor() as cursor:
                if statuses:
                    placeholders = ",".join(["%s"] * len(statuses))
                    cursor.execute(
                        f"SELECT COUNT(*) FROM sandbox_workspaces "
                        f"WHERE user_id = %s AND status IN ({placeholders})",
                        (user_id, *statuses),
                    )
                else:
                    cursor.execute(
                        "SELECT COUNT(*) FROM sandbox_workspaces WHERE user_id = %s",
                        (user_id,),
                    )
                row = cursor.fetchone()
                return int(row["COUNT(*)"] if isinstance(row, dict) else row[0])
        finally:
            conn.close()

    def delete_workspace(self, workspace_id: str) -> bool:
        conn = self._connect()
        try:
            with conn.cursor() as cursor:
                cursor.execute(
                    "DELETE FROM sandbox_workspaces WHERE workspace_id = %s",
                    (workspace_id,),
                )
                deleted = cursor.rowcount > 0
            conn.commit()
            return bool(deleted)
        finally:
            conn.close()

    def get_or_create_user(
        self,
        user_id: str,
        github_id: int,
        username: str,
        display_name: str,
        avatar_url: str,
        email: Optional[str],
        bio: Optional[str],
        now_iso: str,
    ) -> dict:
        """Get existing user by github_id, or create a new one."""
        conn = self._connect()
        try:
            with conn.cursor() as cursor:
                cursor.execute(
                    "SELECT user_id, github_id, username, display_name, avatar_url, email, bio, created_at, last_login_at, is_active FROM users WHERE github_id = %s",
                    (github_id,),
                )
                row = cursor.fetchone()
                if row is not None:
                    cursor.execute(
                        "UPDATE users SET username=%s, display_name=%s, avatar_url=%s, email=%s, bio=%s, last_login_at=%s WHERE github_id=%s",
                        (username, display_name, avatar_url, email, bio, self._iso_to_mysql_datetime(now_iso), github_id),
                    )
                    conn.commit()
                    return {
                        "user_id": str(row["user_id"]),
                        "github_id": int(row["github_id"]),
                        "username": username,
                        "display_name": display_name,
                        "avatar_url": avatar_url,
                        "email": email,
                        "bio": bio,
                        "created_at": self._mysql_datetime_to_iso(row["created_at"]),
                        "last_login_at": now_iso,
                        "is_active": bool(row["is_active"]),
                    }
                cursor.execute(
                    """
                    INSERT INTO users (user_id, github_id, username, display_name, avatar_url, email, bio, created_at, last_login_at, is_active)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, 1)
                    """,
                    (user_id, github_id, username, display_name, avatar_url, email, bio, self._iso_to_mysql_datetime(now_iso), self._iso_to_mysql_datetime(now_iso)),
                )
                conn.commit()
                return {
                    "user_id": user_id,
                    "github_id": github_id,
                    "username": username,
                    "display_name": display_name,
                    "avatar_url": avatar_url,
                    "email": email,
                    "bio": bio,
                    "created_at": now_iso,
                    "last_login_at": now_iso,
                    "is_active": True,
                }
        finally:
            conn.close()

    # ------------------------------------------------------------------ #
    # Multiple bound GitHub accounts per product user
    # ------------------------------------------------------------------ #
    def upsert_github_account(
        self,
        user_id: str,
        github_id: int,
        username: str,
        display_name: str,
        avatar_url: str,
        encrypted_token: Optional[str],
        scopes: str,
        now_iso: str,
        credential_type: str = "oauth_app",
        credential_level: str = "broad",
    ) -> dict:
        """Bind (or refresh) a GitHub account to a product user.

        One GitHub identity can only belong to one product user, so a
        ``github_id`` already bound elsewhere is rejected by the DB's unique
        key. The first bound account becomes primary automatically.
        """
        conn = self._connect()
        try:
            with conn.cursor() as cursor:
                cursor.execute(
                    "SELECT account_id, is_primary FROM github_accounts "
                    "WHERE user_id=%s AND github_id=%s",
                    (user_id, github_id),
                )
                row = cursor.fetchone()
                if row is not None:
                    cursor.execute(
                        "UPDATE github_accounts SET username=%s, display_name=%s, avatar_url=%s, "
                        "token_encrypted=%s, scopes=%s, credential_type=%s, credential_level=%s "
                        "WHERE account_id=%s",
                        (username, display_name, avatar_url, encrypted_token, scopes[:512],
                         credential_type, credential_level, row["account_id"]),
                    )
                    account_id = str(row["account_id"])
                    is_primary = bool(row["is_primary"])
                else:
                    cursor.execute(
                        "SELECT COUNT(*) AS n FROM github_accounts WHERE user_id=%s", (user_id,)
                    )
                    total = int(cursor.fetchone()["n"] or 0)
                    account_id = str(__import__("uuid").uuid4())
                    is_primary = total == 0
                    cursor.execute(
                        """
                        INSERT INTO github_accounts
                          (account_id, user_id, github_id, username, display_name, avatar_url,
                           token_encrypted, scopes, credential_type, credential_level,
                           is_primary, created_at)
                        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                        """,
                        (account_id, user_id, github_id, username, display_name, avatar_url,
                         encrypted_token, scopes[:512], credential_type, credential_level,
                         1 if is_primary else 0, self._iso_to_mysql_datetime(now_iso)),
                    )
                # 没有 active 账号时，把刚绑定/主账号设为 active。
                cursor.execute(
                    "SELECT active_github_account_id FROM users WHERE user_id=%s", (user_id,)
                )
                active_row = cursor.fetchone()
                active = active_row.get("active_github_account_id") if active_row else None
                if not active:
                    chosen = account_id if is_primary else None
                    if chosen is None:
                        cursor.execute(
                            "SELECT account_id FROM github_accounts WHERE user_id=%s "
                            "ORDER BY is_primary DESC, created_at ASC LIMIT 1",
                            (user_id,),
                        )
                        first = cursor.fetchone()
                        chosen = str(first["account_id"]) if first else None
                    if chosen:
                        cursor.execute(
                            "UPDATE users SET active_github_account_id=%s WHERE user_id=%s",
                            (chosen, user_id),
                        )
            conn.commit()
            return {
                "account_id": account_id,
                "user_id": user_id,
                "github_id": github_id,
                "username": username,
                "display_name": display_name,
                "avatar_url": avatar_url,
                "scopes": scopes,
                "credential_type": credential_type,
                "credential_level": credential_level,
                "is_primary": is_primary,
            }
        finally:
            conn.close()

    def set_account_refresh_state(
        self, account_id: str, refresh_token_encrypted: Optional[str], expires_at: Optional[str]
    ) -> None:
        """Persist a GitHub App refresh token and access-token expiry for an account."""
        conn = self._connect()
        try:
            with conn.cursor() as cursor:
                cursor.execute(
                    "UPDATE github_accounts SET token_encrypted=token_encrypted, "
                    "refresh_token_encrypted=%s, token_expires_at=%s WHERE account_id=%s",
                    (refresh_token_encrypted,
                     self._iso_to_mysql_datetime(expires_at) if expires_at else None,
                     account_id),
                )
            conn.commit()
        finally:
            conn.close()

    def update_account_token(
        self, account_id: str, token_encrypted: Optional[str], expires_at: Optional[str],
        refresh_token_encrypted: Optional[str] = None,
    ) -> None:
        """Replace an account's access token after a refresh."""
        conn = self._connect()
        try:
            with conn.cursor() as cursor:
                cursor.execute(
                    "UPDATE github_accounts SET token_encrypted=%s, token_expires_at=%s, "
                    "refresh_token_encrypted=COALESCE(%s, refresh_token_encrypted) WHERE account_id=%s",
                    (token_encrypted,
                     self._iso_to_mysql_datetime(expires_at) if expires_at else None,
                     refresh_token_encrypted, account_id),
                )
            conn.commit()
        finally:
            conn.close()

    def list_github_accounts(self, user_id: str) -> List[dict]:
        """All GitHub accounts bound to a user, primary first."""
        conn = self._connect()
        try:
            with conn.cursor() as cursor:
                cursor.execute(
                    "SELECT account_id, user_id, github_id, username, display_name, avatar_url, "
                    "scopes, credential_type, credential_level, is_primary, created_at, "
                    "last_used_at, token_expires_at FROM github_accounts "
                    "WHERE user_id=%s ORDER BY is_primary DESC, created_at ASC",
                    (user_id,),
                )
                rows = cursor.fetchall() or []
                return [{
                    "account_id": str(r["account_id"]),
                    "user_id": str(r["user_id"]),
                    "github_id": int(r["github_id"]),
                    "username": str(r["username"]),
                    "display_name": str(r["display_name"]),
                    "avatar_url": str(r["avatar_url"]),
                    "scopes": [s for s in str(r["scopes"] or "").split(",") if s],
                    "credential_type": str(r.get("credential_type") or "oauth_app"),
                    "credential_level": str(r.get("credential_level") or "broad"),
                    "is_primary": bool(r["is_primary"]),
                    "created_at": self._mysql_datetime_to_iso(r["created_at"]),
                    "token_expires_at": (
                        self._mysql_datetime_to_iso(r["token_expires_at"])
                        if r.get("token_expires_at") else None
                    ),
                } for r in rows]
        finally:
            conn.close()

    def get_active_github_account(self, user_id: str) -> Optional[dict]:
        """The account to act as: users.active_github_account_id, else primary."""
        conn = self._connect()
        try:
            with conn.cursor() as cursor:
                cursor.execute(
                    "SELECT active_github_account_id FROM users WHERE user_id=%s", (user_id,)
                )
                row = cursor.fetchone()
                active_id = row.get("active_github_account_id") if row else None
                if active_id:
                    cursor.execute(
                        "SELECT account_id, user_id, github_id, username, display_name, avatar_url, "
                        "token_encrypted, scopes, credential_type, credential_level, is_primary, "
                        "refresh_token_encrypted, token_expires_at "
                        "FROM github_accounts WHERE account_id=%s",
                        (active_id,),
                    )
                    acc = cursor.fetchone()
                    if acc is not None:
                        return {
                            "account_id": str(acc["account_id"]),
                            "user_id": str(acc["user_id"]),
                            "github_id": int(acc["github_id"]),
                            "username": str(acc["username"]),
                            "scopes": [s for s in str(acc["scopes"] or "").split(",") if s],
                            "token_encrypted": acc.get("token_encrypted"),
                            "credential_type": str(acc.get("credential_type") or "oauth_app"),
                            "credential_level": str(acc.get("credential_level") or "broad"),
                            "refresh_token_encrypted": acc.get("refresh_token_encrypted"),
                            "token_expires_at": (
                                self._mysql_datetime_to_iso(acc["token_expires_at"])
                                if acc.get("token_expires_at") else None
                            ),
                            "is_primary": bool(acc["is_primary"]),
                        }
                # fallback: primary account
                cursor.execute(
                    "SELECT account_id, user_id, github_id, username, scopes, token_encrypted, "
                    "credential_type, credential_level, is_primary, "
                    "refresh_token_encrypted, token_expires_at "
                    "FROM github_accounts WHERE user_id=%s ORDER BY is_primary DESC, created_at ASC LIMIT 1",
                    (user_id,),
                )
                acc = cursor.fetchone()
                if acc is None:
                    return None
                return {
                    "account_id": str(acc["account_id"]),
                    "user_id": str(acc["user_id"]),
                    "github_id": int(acc["github_id"]),
                    "username": str(acc["username"]),
                    "scopes": [s for s in str(acc["scopes"] or "").split(",") if s],
                    "token_encrypted": acc.get("token_encrypted"),
                    "credential_type": str(acc.get("credential_type") or "oauth_app"),
                    "credential_level": str(acc.get("credential_level") or "broad"),
                    "refresh_token_encrypted": acc.get("refresh_token_encrypted"),
                    "token_expires_at": (
                        self._mysql_datetime_to_iso(acc["token_expires_at"])
                        if acc.get("token_expires_at") else None
                    ),
                    "is_primary": bool(acc["is_primary"]),
                }
        finally:
            conn.close()

    def get_github_account_for_user(self, user_id: str, account_id: str) -> Optional[dict]:
        """Fetch one bound account WITH its encrypted token (for revocation)."""
        conn = self._connect()
        try:
            with conn.cursor() as cursor:
                cursor.execute(
                    "SELECT account_id, user_id, github_id, username, token_encrypted, "
                    "credential_type, scopes FROM github_accounts "
                    "WHERE user_id=%s AND account_id=%s",
                    (user_id, account_id),
                )
                row = cursor.fetchone()
                if row is None:
                    return None
                return {
                    "account_id": str(row["account_id"]),
                    "user_id": str(row["user_id"]),
                    "github_id": int(row["github_id"]),
                    "username": str(row["username"]),
                    "token_encrypted": row.get("token_encrypted"),
                    "credential_type": str(row.get("credential_type") or "oauth_app"),
                    "scopes": [s for s in str(row.get("scopes") or "").split(",") if s],
                }
        finally:
            conn.close()

    def list_github_accounts_with_tokens(self, user_id: str) -> List[dict]:
        """All bound accounts WITH encrypted tokens (logout-time revocation)."""
        conn = self._connect()
        try:
            with conn.cursor() as cursor:
                cursor.execute(
                    "SELECT account_id, user_id, github_id, username, token_encrypted, "
                    "credential_type, scopes FROM github_accounts WHERE user_id=%s",
                    (user_id,),
                )
                rows = cursor.fetchall() or []
                return [{
                    "account_id": str(r["account_id"]),
                    "user_id": str(r["user_id"]),
                    "github_id": int(r["github_id"]),
                    "username": str(r["username"]),
                    "token_encrypted": r.get("token_encrypted"),
                    "credential_type": str(r.get("credential_type") or "oauth_app"),
                    "scopes": [s for s in str(r.get("scopes") or "").split(",") if s],
                } for r in rows]
        finally:
            conn.close()

    def set_active_github_account(self, user_id: str, account_id: str) -> bool:
        """Switch which bound account the product acts as. Returns success."""
        conn = self._connect()
        try:
            with conn.cursor() as cursor:
                cursor.execute(
                    "SELECT 1 FROM github_accounts WHERE user_id=%s AND account_id=%s",
                    (user_id, account_id),
                )
                if cursor.fetchone() is None:
                    return False
                cursor.execute(
                    "UPDATE users SET active_github_account_id=%s WHERE user_id=%s",
                    (account_id, user_id),
                )
            conn.commit()
            return True
        finally:
            conn.close()

    def unbind_github_account(self, user_id: str, account_id: str) -> bool:
        """Remove a bound account (e.g. user revokes access)."""
        conn = self._connect()
        try:
            with conn.cursor() as cursor:
                cursor.execute(
                    "DELETE FROM github_accounts WHERE user_id=%s AND account_id=%s",
                    (user_id, account_id),
                )
                removed = cursor.rowcount > 0
                cursor.execute(
                    "SELECT active_github_account_id FROM users WHERE user_id=%s", (user_id,)
                )
                row = cursor.fetchone()
                if removed and row and row.get("active_github_account_id") == account_id:
                    cursor.execute(
                        "UPDATE users SET active_github_account_id=NULL WHERE user_id=%s", (user_id,)
                    )
            conn.commit()
            return removed
        finally:
            conn.close()

    def save_user_github_token(
        self, user_id: str, encrypted_token: Optional[str], scopes: str = ""
    ) -> None:
        """Persist the (already encrypted) GitHub token and granted scopes."""
        conn = self._connect()
        try:
            with conn.cursor() as cursor:
                cursor.execute(
                    "UPDATE users SET github_token_encrypted=%s, github_scopes=%s WHERE user_id=%s",
                    (encrypted_token, scopes[:512], user_id),
                )
            conn.commit()
        finally:
            conn.close()

    def get_user_github_token(self, user_id: str) -> Optional[str]:
        """Return the stored encrypted token blob (still encrypted) for a user."""
        conn = self._connect()
        try:
            with conn.cursor() as cursor:
                cursor.execute(
                    "SELECT github_token_encrypted, github_scopes FROM users WHERE user_id=%s",
                    (user_id,),
                )
                row = cursor.fetchone()
                if row is None:
                    return None
                return row.get("github_token_encrypted")
        finally:
            conn.close()

    def clear_user_github_token(self, user_id: str) -> None:
        """Drop the stored token (e.g. when the user revokes or re-authorizes)."""
        self.save_user_github_token(user_id, None, "")

    def get_user_by_id(self, user_id: str) -> Optional[dict]:
        """Get user by user_id."""
        conn = self._connect()
        try:
            with conn.cursor() as cursor:
                cursor.execute(
                    "SELECT user_id, github_id, username, display_name, avatar_url, email, bio, created_at, last_login_at, is_active FROM users WHERE user_id = %s",
                    (user_id,),
                )
                row = cursor.fetchone()
                if row is None:
                    return None
                return {
                    "user_id": str(row["user_id"]),
                    "github_id": int(row["github_id"]),
                    "username": str(row["username"]),
                    "display_name": str(row["display_name"]),
                    "avatar_url": str(row["avatar_url"]),
                    "email": row.get("email"),
                    "bio": row.get("bio"),
                    "created_at": self._mysql_datetime_to_iso(row["created_at"]),
                    "last_login_at": self._mysql_datetime_to_iso(row["last_login_at"]),
                    "is_active": bool(row["is_active"]),
                }
        finally:
            conn.close()

    @staticmethod
    def _dump_json(payload: Optional[Dict[str, Any]]) -> Optional[str]:
        if payload is None:
            return None
        return json.dumps(payload, ensure_ascii=False)

    @staticmethod
    def _load_json(payload: Any) -> Optional[Dict[str, Any]]:
        if payload is None:
            return None
        if isinstance(payload, dict):
            return payload
        if isinstance(payload, str):
            try:
                parsed = json.loads(payload)
                if isinstance(parsed, dict):
                    return parsed
                return {"value": parsed}
            except Exception:
                return {"raw": payload}
        return {"value": payload}

    @staticmethod
    def _iso_to_mysql_datetime(value: str) -> datetime:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc).replace(tzinfo=None)

    @staticmethod
    def _mysql_datetime_to_iso(value: Any) -> str:
        if isinstance(value, str):
            parsed = datetime.fromisoformat(value)
        elif isinstance(value, datetime):
            parsed = value
        else:
            parsed = datetime.fromtimestamp(0, timezone.utc)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc).isoformat()
