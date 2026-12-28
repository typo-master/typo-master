"""
Unit tests for FastAPI main endpoints.
"""

import pytest
from unittest.mock import MagicMock, patch, AsyncMock
from fastapi.testclient import TestClient
from datetime import datetime


@pytest.mark.unit
class TestHealthEndpoint:
    """Test health check endpoint."""

    def test_health_check(self, client):
        """Test basic health check."""
        response = client.get("/api/v1/health")
        assert response.status_code == 200
        data = response.json()
        assert data["ok"] is True
        assert data["service"] == "typomaster-backend"
        assert "timestamp" in data


@pytest.mark.unit
class TestConversationsEndpoint:
    """Test conversation endpoints."""

    def test_create_conversation(self, client):
        """Test creating a conversation."""
        response = client.post("/api/v1/conversations")
        assert response.status_code == 200
        data = response.json()
        assert "conversation_id" in data
        assert "created_at" in data
        # Verify conversation was created (can be retrieved)
        conv_id = data["conversation_id"]
        response2 = client.get(f"/api/v1/conversations/{conv_id}/messages")
        assert response2.status_code == 200
        assert response2.json()["conversation_id"] == conv_id

    def test_get_messages(self, client):
        """Test getting conversation messages."""
        # Create conversation first
        create_response = client.post("/api/v1/conversations")
        conv_id = create_response.json()["conversation_id"]

        response = client.get(f"/api/v1/conversations/{conv_id}/messages")
        assert response.status_code == 200
        data = response.json()
        assert data["conversation_id"] == conv_id
        assert "messages" in data
        assert data["messages"] == []  # Empty for new conversation

    def test_get_messages_not_found(self, client):
        """Test getting messages for non-existent conversation."""
        response = client.get("/api/v1/conversations/nonexistent/messages")
        assert response.status_code == 404

    def test_send_message(self, client):
        """Test sending a message."""
        # Create conversation first
        create_response = client.post("/api/v1/conversations")
        conv_id = create_response.json()["conversation_id"]

        response = client.post(
            f"/api/v1/conversations/{conv_id}/messages",
            json={"message": "Hello"},
        )
        assert response.status_code == 200
        data = response.json()
        assert data["success"] is True
        assert "reply" in data

    def test_send_message_empty(self, client):
        """Test sending empty message."""
        response = client.post(
            "/api/v1/conversations/test-conv-123/messages",
            json={"message": ""},
        )
        assert response.status_code == 422  # Validation error


@pytest.mark.unit
class TestWorkflowsEndpoint:
    """Test workflow endpoints."""

    def test_run_workflow(self, client, mock_storage):
        """Test running a workflow."""
        response = client.post(
            "/api/v1/agent/workflows",
            json={
                "workflow": "single_project",
                "owner": "test",
                "repo": "test-repo",
            },
        )
        assert response.status_code == 200
        data = response.json()
        assert "task_id" in data
        assert data["status"] == "queued"

    def test_run_workflow_create_pr_requires_user_github_auth(self, client):
        """A logged-in user without a stored GitHub token cannot open PRs."""
        response = client.post(
            "/api/v1/agent/workflows",
            json={
                "workflow": "single_project",
                "owner": "test",
                "repo": "test-repo",
                "create_pr": True,
            },
        )
        assert response.status_code == 403
        assert "repo scope" in response.json()["detail"]

    def test_run_workflow_missing_params(self, client):
        """Test workflow without required params."""
        response = client.post(
            "/api/v1/agent/workflows",
            json={"workflow": "single_project"},  # Missing owner/repo
        )
        # API returns 422 when params are missing (validation error)
        assert response.status_code == 422

    def test_get_workflow_task(self, client):
        """Test getting workflow task."""
        # Create a workflow task first
        response = client.post(
            "/api/v1/agent/workflows",
            json={
                "workflow": "single_project",
                "owner": "test",
                "repo": "test-repo",
            },
        )
        assert response.status_code == 200
        task_id = response.json()["task_id"]

        # Get the task
        response = client.get(f"/api/v1/agent/workflows/{task_id}")
        assert response.status_code == 200
        data = response.json()
        assert data["task_id"] == task_id
        # Status can be any valid state (queued, running, succeeded, failed)
        assert data["status"] in ["queued", "running", "succeeded", "failed"]

    def test_get_workflow_task_not_found(self, client, mock_storage):
        """Test getting non-existent task."""
        mock_storage.get_workflow_task.return_value = None

        response = client.get("/api/v1/agent/workflows/nonexistent")
        assert response.status_code == 404


@pytest.mark.unit
class TestCapabilitiesEndpoint:
    """Test capabilities endpoint."""

    def test_get_capabilities(self, client, mock_agent_runtime):
        """Test getting capabilities."""
        mock_agent_runtime.get_capabilities.return_value = {
            "skills": [],
            "mcp_servers": [],
        }

        response = client.get("/api/v1/capabilities")
        assert response.status_code == 200
        data = response.json()
        assert "mcp_sse" in data


@pytest.mark.unit
class TestSkillsEndpoint:
    """Test skills endpoints."""

    def test_list_skills(self, client, mock_agent_runtime):
        """Test listing skills."""
        mock_agent_runtime.list_skills.return_value = []

        response = client.get("/api/v1/skills")
        assert response.status_code == 200
        data = response.json()
        assert data["success"] is True
        assert "skills" in data

    def test_execute_skill(self, client, mock_agent_runtime):
        """Test executing a skill."""
        mock_agent_runtime.execute_skill.return_value = {
            "success": True,
            "result": {"test": "data"},
        }

        response = client.post(
            "/api/v1/skills/execute",
            json={"skill_name": "test-skill", "params": {}, "conversation_id": ""},
        )
        assert response.status_code == 200
        data = response.json()
        assert data["success"] is True


@pytest.mark.unit
class TestSkillSpendsTheAllowance:
    """A skill from the REST API can prompt the model: it must draw on the
    caller's free allowance exactly like chat, and a spent allowance is a
    readable refusal rather than a silent platform spend."""

    def test_skill_receives_the_users_ledger_and_identity(self, client):
        from app.agent.runtime import agent_runtime as mocked_runtime

        mocked_runtime.execute_skill.reset_mock()
        mocked_runtime.execute_skill.return_value = {"success": True, "result": {}}
        response = client.post(
            "/api/v1/skills/execute",
            json={"skill_name": "ask_ai", "params": {"question": "hi"}},
        )
        assert response.status_code == 200
        kwargs = mocked_runtime.execute_skill.call_args.kwargs
        assert kwargs["llm_user_id"] == "test-user"
        assert kwargs["quota_storage"] is not None

    def test_exhausted_allowance_skill_carries_the_readable_refusal(self, client):
        from app.agent.runtime import agent_runtime as mocked_runtime
        from app.backend import llm_quota

        mocked_runtime.execute_skill.reset_mock()
        mocked_runtime.execute_skill.side_effect = AsyncMock(return_value={
            "success": False,
            "mode": "llm_skill",
            "code": "llm_quota",
            "error": llm_quota.refusal_message({"granted": 10, "used": 10}),
        })
        response = client.post(
            "/api/v1/skills/execute",
            json={"skill_name": "ask_ai", "params": {"question": "hi"}},
        )
        # The skill contract is a JSON body, not an SSE error event; the
        # refusal must still reach the caller verbatim.
        assert response.status_code == 200
        data = response.json()
        mocked_runtime.execute_skill.side_effect = None
        mocked_runtime.execute_skill.return_value = {"success": True, "result": {}}
        assert data["success"] is False
        assert "免费平台额度已用完" in (data.get("error") or "")


@pytest.mark.unit
class TestGoalPlanSpendsTheAllowance:

    def test_goal_plan_requires_login(self, client):
        from app.backend import main as main_module

        prior = main_module.app.dependency_overrides.get(main_module.get_current_user)
        main_module.app.dependency_overrides[main_module.get_current_user] = lambda: None
        try:
            response = client.post("/api/v1/agent/goals/plan", json={"goal": "security bugs"})
        finally:
            if prior is not None:
                main_module.app.dependency_overrides[main_module.get_current_user] = prior
            else:
                main_module.app.dependency_overrides.pop(main_module.get_current_user, None)
        assert response.status_code == 401

    def test_goal_plan_passes_identity_and_ledger_to_the_runtime(self, client):
        from app.agent.runtime import agent_runtime as mocked_runtime

        mocked_runtime.plan_github_goal.reset_mock()
        mocked_runtime.plan_github_goal.return_value = {
            "success": True, "mode": "goal_planning", "strategy": {"goal": "x"}, "candidates": [],
        }
        response = client.post("/api/v1/agent/goals/plan", json={"goal": "security bugs"})
        assert response.status_code == 200
        kwargs = mocked_runtime.plan_github_goal.call_args.kwargs
        assert kwargs["llm_user_id"] == "test-user"
        assert kwargs["quota_storage"] is not None

    def test_exhausted_allowance_goal_plan_is_a_readable_429(self, client):
        from app.agent.runtime import agent_runtime as mocked_runtime
        from app.backend import llm_quota

        mocked_runtime.plan_github_goal.reset_mock()
        mocked_runtime.plan_github_goal.return_value = {
            "success": False, "code": "llm_quota",
            "error": llm_quota.refusal_message({"granted": 5, "used": 5}),
        }
        response = client.post("/api/v1/agent/goals/plan", json={"goal": "security bugs"})
        assert response.status_code == 429
        assert "免费平台额度已用完" in response.json()["detail"]


@pytest.mark.unit
class TestPermissionsEndpoint:
    """Test permissions endpoints."""

    def test_get_permissions(self, client, mock_agent_runtime):
        """Test getting permissions."""
        mock_agent_runtime.get_permissions.return_value = {}

        response = client.get("/api/v1/permissions")
        assert response.status_code == 200

    def test_update_permissions(self, client, mock_agent_runtime):
        """Test updating permissions."""
        mock_agent_runtime.update_permissions.return_value = {"success": True}

        response = client.put(
            "/api/v1/permissions",
            json={"permissions": {"test": True}},
        )
        assert response.status_code == 200


@pytest.mark.unit
class TestTokenLoginEndpoint:
    """Fallback login when no GitHub OAuth App is configured."""

    def _patch(self, monkeypatch, *, inspect_result=None, inspect_error=None):
        from app.backend import credential_store

        async def fake_inspect(token):
            if inspect_error is not None:
                raise credential_store.CredentialError(*inspect_error)
            return inspect_result

        async def fake_bind(**kwargs):
            return {
                "account_id": "acct-1",
                "username": inspect_result["username"],
                "credential_type": "pat_classic",
                "credential_level": "broad",
                "can_write": True,
            }

        monkeypatch.setattr(credential_store, "inspect_token", fake_inspect)
        monkeypatch.setattr(credential_store, "bind_token_credential", fake_bind)

    def test_token_login_success(self, client, monkeypatch):
        from app.backend import main as main_module

        info = {
            "github_id": 42,
            "username": "octocat",
            "display_name": "The Octocat",
            "avatar_url": "https://example.com/a.png",
            "scopes": ["repo"],
            "credential_type": "pat_classic",
            "credential_level": "broad",
            "can_write": True,
        }
        self._patch(monkeypatch, inspect_result=info)
        main_module._storage.get_or_create_user = (
            lambda uid, gid, login, name, avatar, email, bio, now: {
                "user_id": "u-1", "github_id": gid, "username": login,
                "display_name": name, "avatar_url": avatar, "email": None,
                "bio": None, "created_at": now, "last_login_at": now,
                "is_active": True,
            }
        )
        # Token login must work without an Authorization header.
        client.headers.pop("Authorization", None)
        resp = client.post("/api/v1/auth/token-login", json={"token": "ghp_abcdef"})
        assert resp.status_code == 200
        data = resp.json()
        assert data["token"] and data["refresh_token"]
        assert data["user"]["username"] == "octocat"
        assert data["user"]["can_write"] is True

    def test_token_login_empty_token(self, client):
        client.headers.pop("Authorization", None)
        resp = client.post("/api/v1/auth/token-login", json={"token": "  "})
        assert resp.status_code == 422

    def test_token_login_invalid_token(self, client, monkeypatch):
        from app.backend import credential_store

        self._patch(monkeypatch, inspect_result=None, inspect_error=("Token 无效或已过期", "unauthorized"))
        client.headers.pop("Authorization", None)
        resp = client.post("/api/v1/auth/token-login", json={"token": "ghp_bad"})
        assert resp.status_code == 400
        assert "unauthorized" in resp.json()["detail"]


@pytest.mark.unit
class TestMemorySummaryEndpoint:
    """Real contribution-memory rollup used by the home page."""

    def test_summary_shape(self, client):
        resp = client.get("/api/v1/memory/summary")
        assert resp.status_code == 200
        data = resp.json()
        for key in ("repos_touched", "prs_created", "prs_merged", "prs_rejected",
                    "blocked_repos", "kinds", "stages", "recent", "policy"):
            assert key in data
        assert isinstance(data["recent"], list)


@pytest.mark.unit
class TestLlmQuotaEndpoint:
    """The user must be able to see the free allowance they are spending."""

    def test_usage_reports_the_monthly_allowance(self, client):
        from app.backend import main as main_module

        storage = main_module._storage
        client.post("/api/v1/conversations")
        data = client.get("/api/v1/llm/usage").json()
        assert data["quota"] is not None
        assert data["quota"]["granted"] > 0
        assert data["quota"]["used"] == 0
        assert data["quota"]["remaining"] == data["quota"]["granted"]
        # The same row the gate spends from.
        assert storage.quota  # a ledger row now exists for this user

    def test_usage_without_monthly_flag_has_no_quota(self, client):
        data = client.get("/api/v1/llm/usage?monthly=false").json()
        assert data["period"] == "all"
        assert data["quota"] is None
        assert data["quota_state"] == "month_view_only"

    def test_usage_states_the_allowance_and_the_next_step(self, client):
        """Frontends render "spent → add your own key" from these fields alone,
        so this endpoint is the single source of the guidance."""
        from app.backend import main as main_module

        client.post("/api/v1/conversations")
        data = client.get("/api/v1/llm/usage").json()
        assert data["quota_state"] == "available"
        assert data["next_step"] == {
            "action": "configure_own_key",
            "path": "/settings",
            "fields": ["API 地址", "模型名称", "API Key"],
            "resets_on": "每月 1 号",
            "monthly_grant": 10_000_000,
        }

    def test_usage_reports_exhausted_once_the_allowance_is_spent(self, client):
        from app.backend import main as main_module

        client.post("/api/v1/conversations")
        # The first view creates the month's ledger row (grant, used=0).
        client.get("/api/v1/llm/usage")
        rows = list(main_module._storage.quota.values())
        assert rows, "a ledger row must exist for the user"
        rows[0][0] = rows[0][1]  # granted := used → exhausted
        data = client.get("/api/v1/llm/usage").json()
        assert data["quota"]["exhausted"] is True
        assert data["quota_state"] == "exhausted"
        assert data["next_step"]["path"] == "/settings"


@pytest.mark.unit
class TestNonStreamingChatMetering:
    """The JSON chat path must meter too: previously it passed no user id and no
    sink, so a platform call there was never recorded."""

    def test_chat_passes_user_and_quota_to_the_runtime(self, client):
        from app.agent.runtime import agent_runtime as mocked_runtime

        conv = client.post("/api/v1/conversations").json()["conversation_id"]
        mocked_runtime.chat.reset_mock()
        resp = client.post(
            f"/api/v1/conversations/{conv}/messages",
            json={"message": "Hello"},
        )
        assert resp.status_code == 200
        kwargs = mocked_runtime.chat.call_args.kwargs
        assert kwargs["llm_user_id"] == "test-user"
        assert kwargs["quota_storage"] is not None
        assert callable(kwargs["usage_sink"])

    def test_sink_writes_platform_usage_and_ignores_byok(self, client):
        from app.agent.runtime import agent_runtime as mocked_runtime
        from app.backend import main as main_module

        conv = client.post("/api/v1/conversations").json()["conversation_id"]
        mocked_runtime.chat.reset_mock()
        client.post(f"/api/v1/conversations/{conv}/messages", json={"message": "Hello"})
        sink = mocked_runtime.chat.call_args.kwargs["usage_sink"]
        sink({"platform_funded": True, "total_tokens": 5, "user_id": "test-user"}, None, conv)
        sink({"platform_funded": False, "total_tokens": 99}, None, conv)
        calls = main_module._storage.record_llm_usage_calls
        assert calls == [5]  # only the platform-funded call was recorded


@pytest.mark.unit
class TestExhaustedAllowanceEndpoint:
    """A user who spent the free tokens gets a readable refusal through the API
    contract, not a generic 500."""

    def test_exhausted_allowance_returns_readable_429(self, client):
        from app.backend import main as main_module

        from unittest.mock import AsyncMock

        from app.agent.runtime import agent_runtime as mocked_runtime
        from app.backend import llm_quota

        conv = client.post("/api/v1/conversations").json()["conversation_id"]
        # The gate refuses before the agent runs; the endpoint must surface that
        # refusal as 429 with the readable message, not a generic 500.
        refusal = llm_quota.refusal_message(
            {"granted": 1_000, "used": 1_000, "remaining": 0}
        )
        mocked_runtime.chat = AsyncMock(
            return_value={"success": False, "code": "llm_quota", "error": refusal}
        )
        resp = client.post(
            f"/api/v1/conversations/{conv}/messages", json={"message": "Hello"}
        )
        assert resp.status_code == 429
        detail = resp.json()["detail"]
        assert "免费平台额度已用完" in detail
        assert "API Key" in detail


@pytest.mark.unit
class TestRefusedMessageNotStored:
    """A refused request must not leave its question in the conversation: the
    answer to it would otherwise arrive later, attached to no question."""

    def _messages(self, client, conv_id):
        return client.get(f"/api/v1/conversations/{conv_id}/messages").json()["messages"]

    def test_refused_json_chat_does_not_store_the_user_turn(self, client):
        from unittest.mock import AsyncMock

        from app.agent.runtime import agent_runtime as mocked_runtime

        conv = client.post("/api/v1/conversations").json()["conversation_id"]
        mocked_runtime.chat = AsyncMock(
            return_value={"success": False, "code": "llm_quota", "error": "额度已用完"}
        )
        resp = client.post(
            f"/api/v1/conversations/{conv}/messages", json={"message": "问一句"}
        )
        assert resp.status_code == 429
        assert self._messages(client, conv) == []

    def test_served_json_chat_still_stores_both_turns(self, client):
        from unittest.mock import AsyncMock

        from app.agent.runtime import agent_runtime as mocked_runtime

        mocked_runtime.chat = AsyncMock(
            return_value={"success": True, "reply": "答复", "mode": "agentic"}
        )
        conv = client.post("/api/v1/conversations").json()["conversation_id"]
        resp = client.post(
            f"/api/v1/conversations/{conv}/messages", json={"message": "问一句"}
        )
        assert resp.status_code == 200
        roles = [m["role"] for m in self._messages(client, conv)]
        assert roles == ["user", "assistant"]
