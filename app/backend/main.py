"""
Typo Master Backend API Server

Product-facing API for conversation, capabilities, and agent workflow control.
"""

import asyncio
import re
import uuid
from datetime import datetime, timezone, timedelta
from typing import Any, Dict, List, Literal, Optional

from fastapi import FastAPI, HTTPException, Depends
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field, field_validator

import logging

from app.agent.runtime import WorkflowRunRequest, agent_runtime

logger = logging.getLogger("typomaster.backend")
from app.backend.storage import (
    ConversationNotFoundError,
    MySQLStorage,
    WorkflowTaskNotFoundError,
)

from app.backend.token_cipher import decrypt_token, encrypt_token, encryption_available
from app.backend.oauth_state import (
    PURPOSE_LINK,
    PURPOSE_LOGIN,
    create_oauth_state,
    verify_oauth_state,
)
from app.backend.auth import (
    create_refresh_token,
    environment_warnings,
    get_github_auth_url,
    GITHUB_OAUTH_SCOPE,
    exchange_github_code,
    get_github_token_scopes,
    get_github_user_info,
    create_jwt_token,
    get_current_user,
    require_admin,
    require_login,
    load_user_github_token,
)

# SSE streaming chat route (alongside the legacy JSON chat route)
from app.backend.stream_routes import router as stream_router

# MCP SSE Server
_mcp_router: Optional[Any] = None


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


class HealthResponse(BaseModel):
    ok: bool
    service: str
    timestamp: str


class ConversationCreateResponse(BaseModel):
    conversation_id: str
    created_at: str


class ChatMessageRequest(BaseModel):
    message: str = Field(min_length=1)
    llm_config: Optional[Dict[str, Any]] = None


class ChatMessageRecord(BaseModel):
    role: Literal["user", "assistant"]
    content: str
    created_at: str


class ChatMessageResponse(BaseModel):
    success: bool
    mode: str
    reply: str
    conversation_id: str
    warning: Optional[str] = None
    action_result: Optional[Dict[str, Any]] = None
    model: Optional[str] = None
    contributable: Optional[Dict[str, Any]] = None


class RunWorkflowRequest(BaseModel):
    workflow: Literal["single_project", "batch_projects"] = "single_project"
    create_pr: bool = False
    owner: Optional[str] = None
    repo: Optional[str] = None
    days: int = Field(default=30, ge=1, description="Number of days must be at least 1")
    min_stars: int = Field(default=100, ge=0, description="Minimum stars must be non-negative")
    limit: int = Field(default=5, ge=1, le=100, description="Limit must be between 1 and 100")
    github_token: Optional[str] = Field(default=None, max_length=500)
    work_item_type: Optional[Literal["issue", "pull_request"]] = None
    work_item_number: Optional[int] = Field(default=None, ge=1)
    action: Literal["analyze", "fix", "create_pr"] = "analyze"
    llm_config: Optional[Dict[str, Any]] = None
    # 可选：让这次工作流顺手回报「本账号碰不碰得了这些仓」。不传就不多算，
    # 只回报请求里点了名的 owner/repo 与显式 scope_repos。
    scope_repos: Optional[List[str]] = Field(default=None, max_length=50)


class GoalPlanRequest(BaseModel):
    goal: str = Field(min_length=1, max_length=2000)
    limit: int = Field(default=5, ge=1, le=20)
    min_stars: int = Field(default=0, ge=0)
    github_token: Optional[str] = Field(default=None, max_length=500)
    llm_config: Optional[Dict[str, Any]] = None


class GoalPlanResponse(BaseModel):
    plan_id: str
    success: bool
    mode: str
    strategy: Optional[Dict[str, Any]] = None
    candidates: List[Dict[str, Any]] = Field(default_factory=list)
    total_candidates: int = 0
    requires_confirmation: bool = True
    error: Optional[str] = None


class GoalConfirmRequest(BaseModel):
    repository: str = Field(min_length=3, max_length=256)
    work_item_type: Literal["issue", "pull_request", "repository"] = "repository"
    work_item_number: Optional[int] = Field(default=None, ge=1)
    action: Literal["analyze", "fix", "create_pr"] = "analyze"
    create_pr: bool = False
    github_token: Optional[str] = Field(default=None, max_length=500)
    llm_config: Optional[Dict[str, Any]] = None


class WorkflowTaskResponse(BaseModel):
    task_id: str
    status: str
    created_at: str
    updated_at: str
    result: Optional[Dict[str, Any]] = None
    error: Optional[str] = None
    # 归属（审计 2027-01-01 §6）：谁提的、属于哪类工作。列是后加的，
    # 历史行为 None —— 不知道就不猜。
    user_id: Optional[str] = None
    kind: Optional[str] = None
    # 「本账号碰不碰得了这些仓」。只在会话/工作流点名了仓库时给出；没点名就是
    # None（不猜、不扫整个账号的仓库列表）。
    contributable: Optional[Dict[str, Any]] = None


# Skills an anonymous caller may still execute: introspection only, no repo
# access, no model spend, no outbound side effects.
_ANONYMOUS_SAFE_SKILLS = frozenset({
    "list_capabilities",
    "get_capabilities",
    "capabilities",
})


class SkillExecuteRequest(BaseModel):
    skill_name: str = Field(min_length=1, max_length=256, description="Skill name must be between 1 and 256 characters")
    params: Dict[str, Any] = Field(default_factory=dict)
    skill: Optional[Dict[str, Any]] = None
    conversation_id: str = ""

    @field_validator('skill_name')
    @classmethod
    def validate_skill_name(cls, v: str) -> str:
        """Validate skill name doesn't contain dangerous characters."""
        # Check for potential script injection
        if '<' in v or '>' in v:
            raise ValueError('skill_name cannot contain angle brackets')
        # Check for command injection patterns
        if ';' in v and ('rm' in v.lower() or 'drop' in v.lower() or 'delete' in v.lower()):
            raise ValueError('skill_name contains potentially dangerous characters')
        return v


class SkillExecuteResponse(BaseModel):
    success: bool
    skill_name: str
    mode: str
    message: str
    result: Optional[Dict[str, Any]] = None
    error: Optional[str] = None
    executed_at: str


class SkillUpsertRequest(BaseModel):
    skill: Dict[str, Any] = Field(default_factory=dict)


class MCPServerUpsertRequest(BaseModel):
    server: Dict[str, Any] = Field(default_factory=dict)


class MCPExecuteRequest(BaseModel):
    server_id: str = Field(min_length=1)
    tool_name: str = Field(min_length=1)
    arguments: Dict[str, Any] = Field(default_factory=dict)


class MCPCatalogInstallRequest(BaseModel):
    overrides: Dict[str, Any] = Field(default_factory=dict)


class SQLExecuteRequest(BaseModel):
    database: str = Field(min_length=1, max_length=256)
    query: str = Field(min_length=1)
    args: List[Any] = Field(default_factory=list)
    read_only: bool = True
    max_rows: int = Field(default=200, ge=1, le=10000)

    @field_validator('database')
    @classmethod
    def validate_database_name(cls, v: str) -> str:
        """Validate database name doesn't contain dangerous characters."""
        import re
        # Check for path traversal
        if '..' in v or '/' in v or '\\' in v:
            raise ValueError('database name cannot contain path characters')
        # Check for SQL injection patterns
        if ';' in v or '--' in v or '/*' in v:
            raise ValueError('database name cannot contain SQL special characters')
        # Check for HTML/script tags
        if '<' in v or '>' in v:
            raise ValueError('database name cannot contain angle brackets')
        # Check for valid database name characters (alphanumeric, underscore, hyphen)
        if not re.match(r'^[a-zA-Z0-9_-]+$', v):
            raise ValueError('database name can only contain letters, numbers, underscores, and hyphens')
        return v


class PermissionsUpdateRequest(BaseModel):
    permissions: Dict[str, Any] = Field(default_factory=dict)


app = FastAPI(
    title="Typo Master API",
    version="0.2.0",
    description="Conversation + Agent control API",
)

# Mount the SSE streaming chat route (retains the legacy JSON route above).
app.include_router(stream_router)

# Sandbox control plane: remote runners claim confined jobs from here.
from app.backend.sandbox_routes import router as sandbox_router
app.include_router(sandbox_router)

# Product workspaces: upload a project, run it on a remote worker, read back
# the output. Gated per user, not per admin (see app/backend/workspaces.py).
from app.backend.workspace_routes import router as workspace_router
app.include_router(workspace_router)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


_storage = MySQLStorage.from_env()
_task_lock = asyncio.Lock()
# Plans are deliberately ephemeral.  In particular, credentials are never put
# in this registry, the response, or the workflow task table.
_goal_plans: Dict[str, Dict[str, Any]] = {}
_goal_plan_lock = asyncio.Lock()
_GOAL_PLAN_TTL = timedelta(minutes=30)

app.state.storage = _storage


async def _revoke_account_grant(account: Dict[str, Any]) -> bool:
    """Revoke the GitHub grant behind a bound account.

    Best-effort: if GitHub is unreachable we still drop local state (the user
    can revoke in GitHub settings). Never logs the token.
    """
    from app.backend import github_app
    from app.backend.token_cipher import decrypt_token as _dec

    encrypted = account.get("token_encrypted")
    token = _dec(encrypted) if encrypted else None
    if not token:
        return False
    cred_type = account.get("credential_type", "oauth_app")
    try:
        if cred_type == "github_app":
            ok = await asyncio.to_thread(
                github_app.revoke_app_user_token,
                github_app.GITHUB_APP_CLIENT_ID,
                github_app.GITHUB_APP_CLIENT_SECRET,
                token,
            )
        else:
            ok = await asyncio.to_thread(
                github_app.revoke_user_grant,
                GITHUB_CLIENT_ID,
                GITHUB_CLIENT_SECRET,
                token,
            )
        return bool(ok)
    except Exception as exc:  # noqa: BLE001
        logger.warning("GitHub grant revoke failed (%s): %s", cred_type, type(exc).__name__)
        return False


async def _refresh_app_token(active: Dict[str, Any]) -> Optional[str]:
    """Refresh an expired GitHub App user token and persist the new one.

    Returns the new plaintext token, or None if refresh isn't possible
    (no refresh token, App not configured, or GitHub rejected it) — in which
    case the caller should ask the user to re-authorize.
    """
    from app.backend import github_app
    from app.backend.token_cipher import decrypt_token as _dec

    refresh_enc = active.get("refresh_token_encrypted")
    if not refresh_enc or not github_app.app_configured():
        return None
    refresh_token = _dec(refresh_enc)
    if not refresh_token:
        return None
    try:
        data = await github_app.refresh_user_token(refresh_token)
    except Exception as exc:  # noqa: BLE001
        logger.warning("GitHub App token refresh failed: %s", exc)
        return None
    new_enc = encrypt_token(data["access_token"])
    new_refresh_enc = (
        encrypt_token(data["refresh_token"]) if data.get("refresh_token") else refresh_enc
    )
    if new_enc:
        try:
            await asyncio.to_thread(
                _storage.update_account_token,
                active["account_id"], new_enc,
                github_app.expiry_iso(data.get("expires_in")), new_refresh_enc,
            )
        except Exception as exc:  # pragma: no cover
            logger.warning("Failed to persist refreshed GitHub App token: %s", exc)
    return data["access_token"]


async def _active_account_can_write(current_user: Optional[Dict[str, Any]]) -> bool:
    """Whether the active bound account can write to repos (open PRs).

    For broad credentials (OAuth repo / classic PAT) this needs a repo scope;
    for repo-scoped credentials (GitHub App / fine-grained PAT) the App/PAT
    permissions decide. Absent an account, returns False.
    """
    if not current_user:
        return False
    from app.backend import credentials as _creds

    try:
        active = await asyncio.to_thread(
            _storage.get_active_github_account, current_user["user_id"]
        )
    except Exception:  # pragma: no cover
        return False
    if not active or not active.get("token_encrypted"):
        return False
    return _creds.can_write(active.get("credential_type", "oauth_app"), active.get("scopes") or [])


async def _resolve_user_github_token(
    current_user: Optional[Dict[str, Any]],
    explicit_token: Optional[str],
) -> Optional[str]:
    """Pick the GitHub token to act with.

    Rule: an explicitly supplied token wins; otherwise use the **logged-in
    user's** stored token. A shared server token is never used for user actions.
    """
    if explicit_token:
        return explicit_token
    if not current_user:
        return None
    try:
        active = await asyncio.to_thread(
            _storage.get_active_github_account, current_user["user_id"]
        )
    except Exception:  # pragma: no cover - storage best effort
        active = None
    if active and active.get("token_encrypted"):
        # GitHub App tokens expire after ~8h; refresh transparently if possible.
        from app.backend import github_app

        if active.get("credential_type") == "github_app" and github_app.is_expired(
            active.get("token_expires_at")
        ):
            refreshed = await _refresh_app_token(active)
            if refreshed:
                return refreshed
        return decrypt_token(active["token_encrypted"])
    try:
        return await load_user_github_token(_storage, current_user["user_id"])
    except Exception:  # pragma: no cover - storage best effort
        return None


@app.get("/api/v1/auth/github/url")
async def github_auth_url(
    method: str = "oauth_app",
    current_user: Optional[Dict[str, Any]] = Depends(get_current_user),
) -> Dict[str, Any]:
    """Return a GitHub authorization URL.

    ``method`` selects the authorization method:
    - ``oauth_app`` (default): OAuth App, broad ``repo`` scope.
    - ``github_app``: GitHub App, fine-grained & repo-scoped, 8h token + refresh.

    Anonymous callers get a ``login`` state. Logged-in callers get a ``link``
    state so they can bind an additional GitHub account.
    """
    from app.backend import github_app

    method = (method or "oauth_app").strip().lower()
    if method not in {"oauth_app", "github_app"}:
        raise HTTPException(status_code=422, detail="unsupported authorization method")
    if method == "github_app" and not github_app.app_configured():
        raise HTTPException(
            status_code=503,
            detail="GitHub App is not configured on this server (GITHUB_APP_CLIENT_ID/SECRET).",
        )
    purpose = PURPOSE_LOGIN
    user_id = None
    if current_user is not None:
        purpose = PURPOSE_LINK
        user_id = current_user["user_id"]
    state = create_oauth_state(purpose, user_id, credential_method=method)
    if method == "github_app":
        url = github_app.get_app_auth_url(state)
    else:
        url = get_github_auth_url(state)
    return {"url": url, "purpose": purpose, "method": method}


@app.get("/api/v1/auth/github/callback")
async def github_auth_callback(code: str, state: str = "") -> Dict[str, Any]:
    """Handle GitHub OAuth callback.

    The ``state`` is verified first — an unsigned/expired/absent state is rejected
    (CSRF protection). A ``link`` state binds the GitHub account to the existing
    product user; a ``login`` state creates/updates the product user and issues a JWT.
    Either way the GitHub token is encrypted at rest and stored on the account row.
    """
    state_payload = verify_oauth_state(state)
    if state_payload is None:
        raise HTTPException(status_code=400, detail="Invalid or expired OAuth state")
    from app.backend.oauth_state import consume_state_once

    # The nonce is consumed only after the exchange succeeds. Consuming it first
    # made a *recoverable* failure (GitHub edge timed out) unrecoverable: the
    # user retried the same callback URL and got "OAuth state already used"
    # (prod log 2026-12-27, same state 400 right after the 500).

    from app.backend import github_app

    method = state_payload.get("credential_method", "oauth_app")
    refresh_encrypted = None
    expires_at = None
    credential_type = "oauth_app"
    credential_level = "broad"
    if method == "github_app":
        token_resp = await github_app.exchange_app_code(code)
        access_token = token_resp["access_token"]
        expires_at = github_app.expiry_iso(token_resp.get("expires_in"))
        refresh_encrypted = encrypt_token(token_resp["refresh_token"]) if token_resp.get("refresh_token") else None
        credential_type = "github_app"
        credential_level = "fine"
        scopes = [s.strip() for s in str(token_resp.get("scope") or "").split(",") if s.strip()]
    else:
        access_token = await exchange_github_code(code)
        scopes = await get_github_token_scopes(access_token)
    github_info = await get_github_user_info(access_token)
    # GitHub has now accepted the code (codes are single-use there), so this is
    # the point past which the state can never be usefully retried: burn the
    # nonce here, before the first storage write.
    if not consume_state_once(state_payload):
        raise HTTPException(status_code=400, detail="OAuth state already used")
    now_iso = utc_now_iso()
    encrypted = encrypt_token(access_token)
    if encrypted is None:
        logger.warning("GITHUB_TOKEN_ENCRYPTION_KEY 未配置，用户 GitHub 令牌未保存")

    purpose = state_payload["purpose"]
    if purpose == PURPOSE_LINK:
        user_id = state_payload["user_id"]
        user = await asyncio.to_thread(_storage.get_user_by_id, user_id)
        if user is None:
            raise HTTPException(status_code=400, detail="User for link state not found")
        account = await asyncio.to_thread(
            _storage.upsert_github_account,
            user_id,
            github_info["github_id"],
            github_info["username"],
            github_info.get("display_name") or github_info["username"],
            github_info.get("avatar_url", ""),
            encrypted,
            ",".join(scopes),
            now_iso,
            credential_type,
            credential_level,
        )
        if refresh_encrypted or expires_at:
            await asyncio.to_thread(
                _storage.set_account_refresh_state,
                account["account_id"], refresh_encrypted, expires_at,
            )
        return {
            "success": True,
            "mode": "link",
            "account": account,
            "account_linked": encrypted is not None,
            # 已登录用户不需要换 JWT，返回原会话信息即可。
            "user": user,
        }

    # login: create/update the product user
    user = await asyncio.to_thread(
        _storage.get_or_create_user,
        str(uuid.uuid4()),
        github_info["github_id"],
        github_info["username"],
        github_info["display_name"],
        github_info["avatar_url"],
        github_info.get("email"),
        github_info.get("bio"),
        now_iso,
    )
    account = await asyncio.to_thread(
        _storage.upsert_github_account,
        user["user_id"],
        github_info["github_id"],
        github_info["username"],
        github_info.get("display_name") or github_info["username"],
        github_info.get("avatar_url", ""),
        encrypted,
        ",".join(scopes),
        now_iso,
        credential_type,
        credential_level,
    )
    if refresh_encrypted or expires_at:
        await asyncio.to_thread(
            _storage.set_account_refresh_state,
            account["account_id"], refresh_encrypted, expires_at,
        )
    user = dict(user)
    user["github_scopes"] = scopes
    user["has_github_token"] = encrypted is not None
    user["active_github_account"] = account
    jwt_token = create_jwt_token(user["user_id"], user["username"])
    refresh_token = create_refresh_token(user["user_id"], user["username"])
    return {
        "success": True,
        "mode": "login",
        "token": jwt_token,
        "refresh_token": refresh_token,
        "user": user,
        "token_stored": encrypted is not None,
        "warnings": environment_warnings(),
    }


@app.get("/api/v1/auth/github/credential-kinds")
async def list_credential_kinds() -> Dict[str, Any]:
    """List the supported GitHub authorization methods and their capabilities.

    Useful for the UI: explain OAuth App is broad, GitHub App / fine-grained PAT
    are repo-scoped, and let the user pick.
    """
    from app.backend.credential_store import capability_summary

    return {
        "success": True,
        "kinds": capability_summary(),
        "needed_permissions": ["contents", "pull_requests", "metadata"],
    }


@app.post("/api/v1/auth/github/token")
async def bind_github_token(
    request: Dict[str, Any],
    current_user: Optional[Dict[str, Any]] = Depends(require_login),
) -> Dict[str, Any]:
    """Bind a user-supplied GitHub token (classic/fine-grained PAT) to their account.

    The token is verified against GitHub before it is stored; its type and
    granted scopes determine what the account may do. Never trust the client's
    claim about identity — GitHub's response decides.
    """
    from app.backend.credential_store import CredentialError, bind_token_credential

    token = str(request.get("token") or "").strip()
    if not token:
        raise HTTPException(status_code=422, detail="token is required")
    # 不允许用户借绑定 token 冒充他人账号：未登录不能绑定到自己的账号。
    try:
        account = await bind_token_credential(
            storage=_storage,
            user_id=current_user["user_id"],
            token=token,
            display_name=request.get("display_name"),
        )
    except CredentialError as exc:
        raise HTTPException(status_code=400, detail=f"{exc.code}: {exc}")
    except Exception as exc:  # 唯一键冲突：该 GitHub 身份已绑定到其他产品账号
        if "Duplicate" in str(exc) or "DuplicateKey" in type(exc).__name__ or "1062" in str(exc):
            raise HTTPException(
                status_code=409,
                detail="该 GitHub 身份已绑定到其他产品账号",
            )
        raise
    return {"success": True, "account": account}


@app.get("/api/v1/auth/github/accounts")
async def list_github_accounts(
    current_user: Optional[Dict[str, Any]] = Depends(require_login),
) -> Dict[str, Any]:
    """List the GitHub accounts bound to the current product user."""
    accounts = await asyncio.to_thread(_storage.list_github_accounts, current_user["user_id"])
    active = await asyncio.to_thread(_storage.get_active_github_account, current_user["user_id"])
    active_id = active["account_id"] if active else None
    from app.backend import credentials as _creds

    from app.backend import github_app as _app

    for account in accounts:
        account["active"] = account["account_id"] == active_id
        account["can_write"] = _creds.can_write(
            account.get("credential_type", "oauth_app"), account.get("scopes") or []
        )
        account["label"] = _creds.describe_for_user(
            account.get("credential_type", "oauth_app"), account.get("scopes") or [],
            expires_at=account.get("token_expires_at"),
        )
    return {
        "success": True,
        "accounts": accounts,
        "active_account_id": active_id,
        "github_app_available": _app.app_configured(),
    }


@app.post("/api/v1/auth/github/accounts/{account_id}/activate")
async def activate_github_account(
    account_id: str,
    current_user: Optional[Dict[str, Any]] = Depends(require_login),
) -> Dict[str, Any]:
    """Switch which GitHub account the product acts as."""
    ok = await asyncio.to_thread(
        _storage.set_active_github_account, current_user["user_id"], account_id
    )
    if not ok:
        raise HTTPException(status_code=404, detail="GitHub account not bound to this user")
    return {"success": True, "active_account_id": account_id}


@app.delete("/api/v1/auth/github/accounts/{account_id}")
async def unbind_github_account(
    account_id: str,
    current_user: Optional[Dict[str, Any]] = Depends(require_login),
) -> Dict[str, Any]:
    """Unbind a GitHub account, revoking our GitHub grant for that account.

    We first read the account (to get its token for revocation), then revoke at
    GitHub, then delete locally. Revocation is best-effort: local state is always
    removed so the user's intent is honoured even if GitHub is unreachable.
    """
    accounts = await asyncio.to_thread(_storage.list_github_accounts, current_user["user_id"])
    target = next((a for a in accounts if a["account_id"] == account_id), None)
    if target is None:
        raise HTTPException(status_code=404, detail="GitHub account not bound to this user")
    # Need the encrypted token, which list() doesn't return — fetch the raw row.
    active_or_target = await asyncio.to_thread(
        _storage.get_github_account_for_user, current_user["user_id"], account_id
    )
    revoked = False
    if active_or_target:
        revoked = await _revoke_account_grant(active_or_target)
    removed = await asyncio.to_thread(
        _storage.unbind_github_account, current_user["user_id"], account_id
    )
    if not removed:
        raise HTTPException(status_code=404, detail="GitHub account not bound to this user")
    return {"success": True, "account_id": account_id, "github_revoked": revoked}


@app.post("/api/v1/auth/token-login")
async def token_login(request: Dict[str, Any]) -> Dict[str, Any]:
    """Log in by pasting a GitHub token (classic / fine-grained PAT).

    This is the fallback login when the server has no GitHub OAuth App
    configured (`/auth/github/url` returns "GITHUB_CLIENT_ID is not configured").
    The token is verified against GitHub `/user` first; identity comes from
    GitHub, never from the client. On success we mint the same JWT pair as the
    OAuth callback and bind the token (encrypted) to a github_accounts row.
    """
    from app.backend.credential_store import (
        CredentialError,
        bind_token_credential,
        inspect_token as inspect_github_token,
    )

    token = str(request.get("token") or "").strip()
    if not token:
        raise HTTPException(status_code=422, detail="token is required")

    try:
        info = await inspect_github_token(token)
    except CredentialError as exc:
        raise HTTPException(status_code=400, detail=f"{exc.code}: {exc}") from exc

    now_iso = utc_now_iso()
    user = await asyncio.to_thread(
        _storage.get_or_create_user,
        str(uuid.uuid4()),
        info["github_id"],
        info["username"],
        info["display_name"],
        info["avatar_url"],
        None,
        None,
        now_iso,
    )
    try:
        account = await bind_token_credential(
            storage=_storage,
            user_id=user["user_id"],
            token=token,
            display_name=request.get("display_name"),
        )
    except CredentialError as exc:
        raise HTTPException(status_code=400, detail=f"{exc.code}: {exc}") from exc
    except Exception as exc:  # 该 GitHub 身份已绑定到别的产品账号
        if "1062" in str(exc) or "Duplicate" in str(exc):
            raise HTTPException(status_code=409, detail="该 GitHub 身份已绑定到其他产品账号") from exc
        raise

    user = dict(user)
    user["github_scopes"] = info["scopes"]
    user["has_github_token"] = True
    user["can_write"] = info["can_write"]
    user["active_github_account"] = account
    return {
        "success": True,
        "mode": "token",
        "token": create_jwt_token(user["user_id"], user["username"]),
        "refresh_token": create_refresh_token(user["user_id"], user["username"]),
        "user": user,
        "token_stored": True,
        "warnings": environment_warnings(),
    }


@app.get("/api/v1/auth/me")
async def get_me(current_user: Optional[Dict[str, Any]] = Depends(get_current_user)) -> Dict[str, Any]:
    """Return current user info if logged in, or anonymous status.

    Also reports the bound GitHub accounts (multi-account) and whether an
    active account can open/manage PRs.
    """
    if current_user is None:
        return {"authenticated": False, "user": None}
    from app.backend import credentials as _creds

    token = await _resolve_user_github_token(current_user, None)
    accounts = await asyncio.to_thread(_storage.list_github_accounts, current_user["user_id"])
    active = await asyncio.to_thread(_storage.get_active_github_account, current_user["user_id"])
    active_id = active["account_id"] if active else None
    write_ready = False
    for account in accounts:
        can_write = _creds.can_write(
            account.get("credential_type", "oauth_app"), account.get("scopes") or []
        )
        account["active"] = account["account_id"] == active_id
        account["can_write"] = can_write
        account["label"] = _creds.describe_for_user(
            account.get("credential_type", "oauth_app"), account.get("scopes") or [],
            expires_at=account.get("token_expires_at"),
        )
        if account["active"]:
            write_ready = can_write
    user = dict(current_user)
    user["has_github_token"] = token is not None
    user["can_write"] = write_ready
    user["github_accounts"] = accounts
    user["active_github_account_id"] = active_id
    from app.backend import github_app as _app
    from app.backend.auth import environment_warnings

    return {
        "authenticated": True,
        "user": user,
        "github_write_ready": write_ready,
        "github_accounts": accounts,
        "active_github_account_id": active_id,
        "github_app_available": _app.app_configured(),
        "warnings": environment_warnings(),
    }


@app.get("/api/v1/llm/usage")
async def llm_usage(
    current_user: Optional[Dict[str, Any]] = Depends(get_current_user),
    monthly: bool = True,
) -> Dict[str, Any]:
    """Platform AI usage for the current user.

    BYOK calls are absent by construction: they never enter ``llm_usage``. The
    response tells the user which path they are on so the UI can state plainly
    that their own key costs them nothing on this platform.
    """
    if current_user is None:
        return {
            "authenticated": False,
            "mode": "byok_only",
            "usage": None,
            "platform_llm_enabled": False,
        }
    from src.agent_framework.llm_credentials import PlatformLLMConfig

    since = None
    if monthly:
        now = datetime.now(timezone.utc)
        first_of_month = now.replace(
            day=1, hour=0, minute=0, second=0, microsecond=0
        )
        since = first_of_month.isoformat()
    usage = await asyncio.to_thread(
        _storage.llm_usage_summary, current_user["user_id"], since
    )
    platform = PlatformLLMConfig.from_env()
    from app.backend import llm_quota

    # The free allowance is monthly, so it is only meaningful for the month view.
    quota = None
    if monthly:
        quota = await asyncio.to_thread(
            llm_quota.StorageQuota(_storage, current_user["user_id"]).snapshot
        )
    if quota is None:
        quota_state = "month_view_only"
    else:
        quota_state = "exhausted" if quota.get("exhausted") else "available"
    return {
        "authenticated": True,
        "period": "month" if monthly else "all",
        "usage": usage,
        "quota": quota,
        # A machine-readable state so the chat panel and the settings page
        # both render "spent → add your own key" without parsing prose.
        "quota_state": quota_state,
        "platform_llm_enabled": platform.configured,
        "pricing": platform.pricing,
        # The next step once the free allowance is spent: which page, which
        # fields, and when the grant comes back. Single source for the UI.
        "next_step": {
            "action": "configure_own_key",
            "path": llm_quota.SETTINGS_PATH,
            "fields": ["API 地址", "模型名称", "API Key"],
            "resets_on": "每月 1 号",
            "monthly_grant": llm_quota.default_grant(),
        },
    }


@app.post("/api/v1/auth/refresh")
async def refresh_session(request: Dict[str, Any]) -> Dict[str, Any]:
    """Exchange a valid refresh token for a new access token.

    Access tokens are short-lived (default 24h); the frontend refreshes them
    silently so users aren't logged out mid-session.
    """
    from app.backend.auth import verify_refresh_token

    refresh_token = str(request.get("refresh_token") or "").strip()
    if not refresh_token:
        raise HTTPException(status_code=422, detail="refresh_token is required")
    payload = verify_refresh_token(refresh_token)
    if payload is None:
        raise HTTPException(status_code=401, detail="Invalid or expired refresh token")
    user = await asyncio.to_thread(_storage.get_user_by_id, payload["user_id"])
    if user is None or not user.get("is_active", False):
        raise HTTPException(status_code=401, detail="User not found or inactive")
    return {
        "success": True,
        "token": create_jwt_token(user["user_id"], user["username"]),
        "refresh_token": create_refresh_token(user["user_id"], user["username"]),
    }


@app.post("/api/v1/auth/logout")
async def logout(
    request: Optional[Dict[str, Any]] = None,
    current_user: Optional[Dict[str, Any]] = Depends(get_current_user),
) -> Dict[str, Any]:
    """Logout. Client removes its JWT; optionally revoke GitHub grants.

    ``{"revoke_github": true}`` also revokes our GitHub access for all bound
    accounts (both local tokens and, best-effort, the GitHub grant) — used by
    "退出并撤销授权".
    """
    revoke = bool((request or {}).get("revoke_github"))
    revoked = 0
    if revoke and current_user is not None:
        raw = await asyncio.to_thread(_storage.list_github_accounts_with_tokens, current_user["user_id"])
        for account in raw:
            if await _revoke_account_grant(account):
                revoked += 1
            await asyncio.to_thread(
                _storage.unbind_github_account, current_user["user_id"], account["account_id"]
            )
    return {"success": True, "message": "Logged out", "github_revoked": revoked}


@app.on_event("startup")
async def startup_event() -> None:
    global _mcp_router
    await asyncio.to_thread(_storage.initialize)
    await agent_runtime.initialize()
    # Workspaces share the sandbox queue and runner tokens, and mirror queue
    # transitions into their own rows. Without this the product routes answer
    # 503 ("workspaces are not enabled") rather than half-working.
    try:
        from app.backend import sandbox_routes as _sandbox_routes
        from app.backend import workspaces as _workspaces
        from app.backend.workspace_routes import _staging_root

        store = _workspaces.init_workspace_store(
            _storage,
            _staging_root(),
            _sandbox_routes._queue,
            _sandbox_routes._tokens,
        )
        store.start_sync_loop()
        print(f"Workspace store initialized at {_staging_root()}")
    except Exception as exc:  # noqa: BLE001 - a broken workspace must not stop the API
        print(f"Failed to initialize workspace store: {exc}")
    # Initialize MCP SSE Server
    try:
        from app.agent.mcp_sse_server import create_mcp_router
        _mcp_router = create_mcp_router(agent_runtime)
        app.include_router(_mcp_router, prefix="/mcp")
        print("MCP SSE Server initialized at /mcp")
    except Exception as e:
        print(f"Failed to initialize MCP SSE Server: {e}")


@app.on_event("shutdown")
async def shutdown_event() -> None:
    global _mcp_router
    from app.backend.workspaces import get_workspace_store

    store = get_workspace_store()
    if store is not None:
        store.stop()
    await agent_runtime.shutdown()
    # Shutdown MCP SSE Server
    if _mcp_router and hasattr(_mcp_router, 'mcp_server'):
        await _mcp_router.mcp_server.shutdown()


@app.get("/api/v1/health", response_model=HealthResponse)
async def health() -> HealthResponse:
    return HealthResponse(ok=True, service="typomaster-backend", timestamp=utc_now_iso())


@app.get("/api/v1/capabilities")
async def capabilities() -> Dict[str, Any]:
    caps = await agent_runtime.get_capabilities()
    from app.backend.credential_store import capability_summary

    caps["github_auth"] = {
        "login": "github_oauth",
        "oauth_scope": GITHUB_OAUTH_SCOPE,
        "token_encryption_configured": encryption_available(),
        "per_user_token": True,
        "authorization_methods": capability_summary(),
        "description": "Login uses GitHub OAuth (identity only). Write actions (opening PRs) "
                       "require separate authorization: OAuth repo scope, a GitHub App install, "
                       "or a classic/fine-grained PAT.",
    }
    # Add MCP SSE endpoint info
    caps["mcp_sse"] = {
        "enabled": True,
        "endpoint": "/mcp/sse",
        "messages_endpoint": "/mcp/messages",
        "description": "MCP SSE Server for external clients to call TypoAgent"
    }
    return caps


@app.get("/api/v1/skills")
async def list_skills() -> Dict[str, Any]:
    skills = await agent_runtime.list_skills()
    return {"success": True, "skills": skills}


@app.put("/api/v1/skills/{skill_name}")
async def upsert_skill(skill_name: str, request: SkillUpsertRequest, _admin: Dict[str, Any] = Depends(require_admin)) -> Dict[str, Any]:
    result = await agent_runtime.upsert_skill(skill_name, request.skill)
    if not result.get("success", False):
        raise HTTPException(status_code=400, detail=result.get("error", "upsert skill failed"))
    return result


@app.delete("/api/v1/skills/{skill_name}")
async def delete_skill(skill_name: str, _admin: Dict[str, Any] = Depends(require_admin)) -> Dict[str, Any]:
    result = await agent_runtime.delete_skill(skill_name)
    if not result.get("success", False):
        raise HTTPException(status_code=400, detail=result.get("error", "delete skill failed"))
    return result


@app.get("/api/v1/mcp/servers")
async def list_mcp_servers() -> Dict[str, Any]:
    return await agent_runtime.list_mcp_servers()


@app.get("/api/v1/mcp/catalog")
async def list_mcp_catalog(q: str = "") -> Dict[str, Any]:
    return await agent_runtime.list_mcp_catalog(query=q)


@app.post("/api/v1/mcp/catalog/{catalog_id}/install")
async def install_mcp_catalog(catalog_id: str, request: MCPCatalogInstallRequest, _admin: Dict[str, Any] = Depends(require_admin)) -> Dict[str, Any]:
    result = await agent_runtime.install_mcp_from_catalog(catalog_id, overrides=request.overrides)
    if not result.get("success", False):
        raise HTTPException(status_code=400, detail=result.get("error", "install mcp catalog failed"))
    return result


@app.put("/api/v1/mcp/servers/{server_id}")
async def upsert_mcp_server(server_id: str, request: MCPServerUpsertRequest, _admin: Dict[str, Any] = Depends(require_admin)) -> Dict[str, Any]:
    result = await agent_runtime.upsert_mcp_server(server_id, request.server)
    if not result.get("success", False):
        raise HTTPException(status_code=400, detail=result.get("error", "upsert mcp server failed"))
    return result


@app.delete("/api/v1/mcp/servers/{server_id}")
async def delete_mcp_server(server_id: str, _admin: Dict[str, Any] = Depends(require_admin)) -> Dict[str, Any]:
    result = await agent_runtime.delete_mcp_server(server_id)
    if not result.get("success", False):
        raise HTTPException(status_code=400, detail=result.get("error", "delete mcp server failed"))
    return result


@app.post("/api/v1/mcp/servers/{server_id}/probe")
async def probe_mcp_server(server_id: str, _admin: Dict[str, Any] = Depends(require_admin)) -> Dict[str, Any]:
    result = await agent_runtime.probe_mcp_server(server_id)
    if not result.get("success", False):
        raise HTTPException(status_code=400, detail=result.get("error", "probe mcp server failed"))
    return result


@app.post("/api/v1/mcp/execute")
async def execute_mcp_tool(request: MCPExecuteRequest, _admin: Dict[str, Any] = Depends(require_admin)) -> Dict[str, Any]:
    result = await agent_runtime.execute_mcp_tool(
        server_id=request.server_id,
        tool_name=request.tool_name,
        arguments=request.arguments,
    )
    if not result.get("success", False):
        raise HTTPException(status_code=400, detail=result.get("error", "mcp execution failed"))
    return result


@app.post("/api/v1/sql/execute")
async def execute_sql(request: SQLExecuteRequest, _admin: Dict[str, Any] = Depends(require_admin)) -> Dict[str, Any]:
    result = await agent_runtime.execute_sql(
        database=request.database,
        query=request.query,
        args=request.args,
        read_only=request.read_only,
        max_rows=request.max_rows,
    )
    if not result.get("success", False):
        raise HTTPException(status_code=400, detail=result.get("error", "sql execution failed"))
    return result


@app.get("/api/v1/permissions")
async def get_permissions() -> Dict[str, Any]:
    return agent_runtime.get_permissions()


@app.put("/api/v1/permissions")
async def update_permissions(request: PermissionsUpdateRequest, _admin: Dict[str, Any] = Depends(require_admin)) -> Dict[str, Any]:
    result = agent_runtime.update_permissions(request.permissions)
    if not result.get("success", False):
        raise HTTPException(status_code=400, detail=result.get("error", "update permissions failed"))
    return result


@app.post("/api/v1/conversations", response_model=ConversationCreateResponse)
async def create_conversation(
    current_user: Optional[Dict[str, Any]] = Depends(get_current_user),
) -> ConversationCreateResponse:
    if current_user is None:
        raise HTTPException(status_code=401, detail="Login required to create conversations")
    conversation_id = str(uuid.uuid4())
    created_at = utc_now_iso()
    await asyncio.to_thread(_storage.create_conversation, conversation_id, created_at)
    return ConversationCreateResponse(
        conversation_id=conversation_id,
        created_at=created_at,
    )


@app.get("/api/v1/conversations/{conversation_id}/messages")
async def list_messages(conversation_id: str) -> Dict[str, Any]:
    messages = await asyncio.to_thread(_storage.get_conversation_messages, conversation_id)
    if messages is None:
        raise HTTPException(status_code=404, detail="conversation not found")
    return {
        "conversation_id": conversation_id,
        "messages": messages,
    }


@app.post(
    "/api/v1/conversations/{conversation_id}/messages",
    response_model=ChatMessageResponse,
)
async def send_message(
    conversation_id: str,
    request: ChatMessageRequest,
    current_user: Optional[Dict[str, Any]] = Depends(get_current_user),
) -> ChatMessageResponse:
    # 检查登录状态
    if current_user is None:
        raise HTTPException(status_code=401, detail="Login required to send messages")
    messages = await asyncio.to_thread(_storage.get_conversation_messages, conversation_id)
    if messages is None:
        raise HTTPException(status_code=404, detail="conversation not found")

    user_record = ChatMessageRecord(
        role="user",
        content=request.message,
        created_at=utc_now_iso(),
    )
    user_github_token = await _resolve_user_github_token(current_user, None)
    def record_usage(record: Dict[str, Any], credential, conversation: str) -> None:
        try:
            _storage.record_llm_usage(record)
        except Exception:  # pragma: no cover - billing must not break chat
            logger.exception("failed to record platform LLM usage")

    runtime_result = await agent_runtime.chat(
        request.message,
        [*messages, user_record.model_dump()],
        conversation_id=conversation_id,
        llm_config=request.llm_config,
        github_token=user_github_token,
        llm_user_id=current_user["user_id"],
        usage_sink=record_usage,
        quota_storage=_storage,
    )
    if not runtime_result.get("success", False):
        # An exhausted free allowance is the caller's state, not a server
        # fault: 429 with the same readable refusal the stream path emits.
        if runtime_result.get("code") == "llm_quota":
            raise HTTPException(
                status_code=429, detail=runtime_result.get("error", "quota exhausted")
            )
        raise HTTPException(status_code=500, detail=runtime_result.get("error", "chat failed"))

    # The user turn is saved only once the request was actually served: a
    # refused request must not leave the question sitting in the history with
    # no reply, which is what happened when it was saved up front (prod
    # 2026-12-27: two refused messages were later answered together).
    try:
        await asyncio.to_thread(
            _storage.append_message,
            conversation_id,
            user_record.role,
            user_record.content,
            user_record.created_at,
        )
    except ConversationNotFoundError:
        raise HTTPException(status_code=404, detail="conversation not found")

    reply_text = runtime_result.get("reply", "")
    assistant_record = ChatMessageRecord(
        role="assistant",
        content=reply_text,
        created_at=utc_now_iso(),
    )
    try:
        await asyncio.to_thread(
            _storage.append_message,
            conversation_id,
            assistant_record.role,
            assistant_record.content,
            assistant_record.created_at,
        )
    except ConversationNotFoundError:
        raise HTTPException(status_code=404, detail="conversation not found")

    # 这条消息点名了哪些仓库？只看用户原话与 agent 的回覆，用来回答
    # 「我碰不碰得了这些仓」——没点名就不算，避免凭空扫一遍账号。
    mentioned = _mentioned_repos(f"{request.message}\n{reply_text}")
    return ChatMessageResponse(
        success=True,
        mode=runtime_result.get("mode", "fallback"),
        reply=reply_text,
        conversation_id=conversation_id,
        warning=runtime_result.get("warning"),
        action_result=runtime_result.get("action_result"),
        model=runtime_result.get("model"),
        contributable=_contributable_table(current_user, mentioned),
    )


@app.post("/api/v1/agent/workflows", response_model=WorkflowTaskResponse)
async def run_workflow(
    request: RunWorkflowRequest,
    current_user: Optional[Dict[str, Any]] = Depends(get_current_user),
) -> WorkflowTaskResponse:
    # A workflow spends the *service* GitHub token and server compute. Anonymous
    # callers must not start one, or anything that can reach the loopback port
    # (a sandboxed job included) could burn the shared quota and pre-fetch repos.
    if current_user is None:
        raise HTTPException(status_code=401, detail="Login required to start a workflow")
    if request.workflow == "single_project":
        if not request.owner or not request.repo:
            raise HTTPException(status_code=422, detail="owner and repo are required for single_project workflow")
    # Act as the logged-in user when they authorized GitHub write access.
    user_token = await _resolve_user_github_token(current_user, request.github_token)
    if user_token:
        request.github_token = user_token
    if request.create_pr and current_user is not None and not request.github_token:
        # A logged-in user must authorize us to write before we open PRs on
        # their behalf — we never borrow the shared server token.
        raise HTTPException(
            status_code=403,
            detail="GitHub write authorization is required to create pull requests. "
                   "Authorize via OAuth (repo scope), a GitHub App install, or a PAT "
                   "at /api/v1/auth/github/token.",
        )
    if (
        request.create_pr
        and current_user is not None
        and request.github_token
        and not await _active_account_can_write(current_user)
    ):
        # Token exists but the active credential only has read access.
        raise HTTPException(
            status_code=403,
            detail="The active GitHub credential lacks write access. "
                   "Re-authorize with write permission or switch to another bound account.",
        )

    task_id = str(uuid.uuid4())
    created_at = utc_now_iso()
    # Attribution is fixed at creation time (§6 观测缺口): who ran it, what kind.
    # The response carries it too, so a caller that never polls still sees it.
    task_user_id = current_user["user_id"]
    task_kind = _workflow_kind(request.workflow, request.create_pr)
    scope_repos = list(request.scope_repos or [])
    if request.owner and request.repo:
        scope_repos.insert(0, f"{request.owner}/{request.repo}")
    contributable = _contributable_table(current_user, scope_repos)
    async with _task_lock:
        await asyncio.to_thread(
            _storage.create_workflow_task,
            task_id,
            "queued",
            created_at,
            created_at,
            None,
            None,
            user_id=task_user_id,
            kind=task_kind,
        )

    asyncio.create_task(_execute_workflow_task(task_id, request))
    return WorkflowTaskResponse(
        task_id=task_id,
        status="queued",
        created_at=created_at,
        updated_at=created_at,
        result=None,
        error=None,
        user_id=task_user_id,
        kind=task_kind,
        contributable=contributable,
    )


@app.post("/api/v1/agent/goals/plan", response_model=GoalPlanResponse)
async def plan_github_goal(
    request: GoalPlanRequest,
    current_user: Optional[Dict[str, Any]] = Depends(get_current_user),
) -> GoalPlanResponse:
    """Create a read-only GitHub plan from a natural-language goal."""
    # The planner prompts the model to decompose the goal; an anonymous caller
    # has no allowance to draw on, so this endpoint requires a login like the
    # other spend paths.
    if current_user is None:
        raise HTTPException(status_code=401, detail="Login required to plan a goal")
    result = await agent_runtime.plan_github_goal(
        goal=request.goal,
        limit=request.limit,
        min_stars=request.min_stars,
        github_token=request.github_token,
        llm_config=request.llm_config,
        llm_user_id=current_user["user_id"],
        quota_storage=_storage,
    )
    if not result.get("success", False):
        error = str(result.get("error", "goal planning failed"))
        if result.get("code") == "llm_quota":
            raise HTTPException(status_code=429, detail=error)
        status_code = 403 if "permission" in error.lower() else 400
        raise HTTPException(status_code=status_code, detail=error)
    plan_id = str(uuid.uuid4())
    now = datetime.now(timezone.utc)
    # Store only the reviewed, read-only result.  The request token must be
    # supplied again when the user confirms execution.
    async with _goal_plan_lock:
        expired = [key for key, value in _goal_plans.items() if value["expires_at"] <= now]
        for key in expired:
            _goal_plans.pop(key, None)
        _goal_plans[plan_id] = {
            "goal": request.goal,
            "strategy": result.get("strategy", {}),
            "candidates": result.get("candidates", []),
            "created_at": now,
            "expires_at": now + _GOAL_PLAN_TTL,
        }
    return GoalPlanResponse(plan_id=plan_id, **result)


@app.post("/api/v1/agent/goals/{plan_id}/confirm", response_model=WorkflowTaskResponse)
async def confirm_github_goal(plan_id: str, request: GoalConfirmRequest) -> WorkflowTaskResponse:
    """Validate a reviewed plan selection, then queue the explicit action."""
    async with _goal_plan_lock:
        plan = _goal_plans.get(plan_id)
    if plan is None or plan["expires_at"] <= datetime.now(timezone.utc):
        raise HTTPException(status_code=404, detail="goal plan not found or expired")

    candidate = next((item for item in plan["candidates"]
                      if item.get("repository") == request.repository), None)
    if candidate is None:
        raise HTTPException(status_code=400, detail="repository is not part of this goal plan")

    if request.work_item_type == "issue":
        allowed = {item.get("number") for item in candidate.get("issues", [])}
    elif request.work_item_type == "pull_request":
        allowed = {item.get("number") for item in candidate.get("pull_requests", [])}
    else:
        allowed = set()
    if request.work_item_type != "repository" and request.work_item_number not in allowed:
        raise HTTPException(status_code=400, detail="work item is not part of this goal plan")
    if request.work_item_type == "repository" and request.work_item_number is not None:
        raise HTTPException(status_code=400, detail="repository work does not accept a work item number")
    if request.create_pr and request.action != "create_pr":
        raise HTTPException(status_code=400, detail="create_pr requires action=create_pr")
    if request.action == "create_pr" and not request.create_pr:
        raise HTTPException(status_code=400, detail="action=create_pr requires create_pr=true")
    if request.work_item_type == "pull_request" and request.action != "analyze":
        raise HTTPException(status_code=400, detail="pull request selections support analysis only")
    if request.work_item_type == "repository" and (request.action != "analyze" or request.create_pr):
        raise HTTPException(status_code=400, detail="repository selections support analysis only")

    owner, repo = request.repository.split("/", 1)
    if not owner or not repo or "/" in repo:
        raise HTTPException(status_code=400, detail="repository must be in owner/repo format")
    # PR creation is an explicit second-level permission; callers cannot turn
    # it on accidentally through a planning response.
    workflow_request = RunWorkflowRequest(
        workflow="single_project",
        create_pr=bool(request.create_pr and request.action == "create_pr"),
        owner=owner,
        repo=repo,
        github_token=request.github_token,
        work_item_type=None if request.work_item_type == "repository" else request.work_item_type,
        work_item_number=request.work_item_number,
        action=request.action,
        llm_config=request.llm_config,
    )
    task_id = str(uuid.uuid4())
    created_at = utc_now_iso()
    task_user_id = current_user["user_id"] if current_user else None
    task_kind = _workflow_kind(workflow_request.workflow, workflow_request.create_pr)
    async with _task_lock:
        await asyncio.to_thread(
            _storage.create_workflow_task, task_id, "queued", created_at, created_at, None, None,
            user_id=task_user_id,
            kind=task_kind,
        )
    asyncio.create_task(_execute_workflow_task(task_id, workflow_request))
    return WorkflowTaskResponse(task_id=task_id, status="queued", created_at=created_at,
                                updated_at=created_at, result=None, error=None,
                                user_id=task_user_id, kind=task_kind)


@app.post("/api/v1/skills/execute", response_model=SkillExecuteResponse)
async def execute_skill(
    request: SkillExecuteRequest,
    current_user: Optional[Dict[str, Any]] = Depends(get_current_user),
) -> SkillExecuteResponse:
    # Same reasoning as run_workflow: a skill can clone repos, call the platform
    # model, or run webhooks. Anonymous access is limited to introspection.
    if current_user is None and str(request.skill_name) not in _ANONYMOUS_SAFE_SKILLS:
        raise HTTPException(status_code=401, detail="Login required to execute this skill")
    user_token = await _resolve_user_github_token(current_user, None)
    if user_token:
        # Skills like web3_autopilot / web3_contribute_and_pr pick this up.
        request.params = dict(request.params or {})
        request.params.setdefault("github_token", user_token)
    result = await agent_runtime.execute_skill(
        skill_name=request.skill_name,
        params=request.params,
        skill_definition=request.skill,
        conversation_id=request.conversation_id,
        # A skill can prompt the model (ask_ai, custom "llm" executors, the
        # PR writer) — it draws on the caller's free allowance like chat does.
        llm_user_id=current_user["user_id"] if current_user else None,
        quota_storage=_storage,
    )

    # Check for permission/security errors
    error_msg = result.get("error", "")
    if error_msg and "permission denied" in error_msg.lower():
        raise HTTPException(status_code=403, detail=error_msg)

    return SkillExecuteResponse(
        success=bool(result.get("success", False)),
        skill_name=request.skill_name,
        mode=str(result.get("mode", "skill")),
        message=str(result.get("message", "")),
        result=result.get("result") if isinstance(result.get("result"), dict) else None,
        error=result.get("error"),
        executed_at=utc_now_iso(),
    )


@app.get("/api/v1/agent/workflows/{task_id}", response_model=WorkflowTaskResponse)
async def get_workflow_task(task_id: str) -> WorkflowTaskResponse:
    task = await asyncio.to_thread(_storage.get_workflow_task, task_id)
    if task is None:
        raise HTTPException(status_code=404, detail="task not found")
    return _serialize_task(task_id, task)


async def _execute_workflow_task(task_id: str, request: RunWorkflowRequest) -> None:
    try:
        await asyncio.to_thread(
            _storage.update_workflow_task,
            task_id,
            "running",
            utc_now_iso(),
            None,
            None,
        )
    except WorkflowTaskNotFoundError:
        return

    try:
        result = await agent_runtime.run_workflow(
            WorkflowRunRequest(
                workflow=request.workflow,
                create_pr=request.create_pr,
                owner=request.owner,
                repo=request.repo,
                github_token=request.github_token,
                days=request.days,
                min_stars=request.min_stars,
                limit=request.limit,
                work_item_type=request.work_item_type,
                work_item_number=request.work_item_number,
                action=request.action,
                llm_config=request.llm_config,
            )
        )
        status = "succeeded" if result.get("success", False) else "failed"
        error = None if status == "succeeded" else result.get("error", "workflow failed")
        await asyncio.to_thread(
            _storage.update_workflow_task,
            task_id,
            status,
            utc_now_iso(),
            result,
            error,
        )
    except Exception as exc:
        await asyncio.to_thread(
            _storage.update_workflow_task,
            task_id,
            "failed",
            utc_now_iso(),
            {"success": False, "error": str(exc)},
            str(exc),
        )


#: 消息里出现的 ``owner/repo``。GitHub 的 owner/name 只由字母数字与 ``-._`` 组成，
#: 所以用严格边界匹配；文件扩展名与裸路径由下面的排除规则挡掉。
_REPO_MENTION_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*/[A-Za-z0-9][A-Za-z0-9._-]*")

#: 带 scheme 的 URL 整段先抹掉，免得好端端的链接被拆成 `github.com/owner`。
_URL_TOKEN_RE = re.compile(r"(?:https?|ssh|git)://[^\s，。、;；\"']+", re.IGNORECASE)

#: 看起来像文件名而不是仓库名的后缀（bar/foo.py 是路径，bar/foo 才是仓库）。
_FILE_SUFFIXES = frozenset({
    "md", "txt", "py", "js", "ts", "tsx", "jsx", "json", "yml", "yaml", "toml",
    "ini", "cfg", "css", "html", "htm", "sh", "go", "rs", "java", "kt", "rb",
    "php", "png", "jpg", "jpeg", "svg", "gif", "lock", "xml", "vue", "sql",
})


def _mentioned_repos(text: str, limit: int = 10) -> List[str]:
    """从一段自然语言里抽出被点名的仓库（去重、保序、限量）。

    这是**启发式**：只用来决定「要不要把碰不碰得了的判定带回去」。误报的代价是
    多一条 ``not_opted_in`` 条目，本身不会允许任何提交。
    """
    if not isinstance(text, str) or not text:
        return []
    # 链接是链接，不是仓库名：`https://github.com/a/b` 的 host 段不该被当 owner。
    text = _URL_TOKEN_RE.sub(" ", text)
    found: List[str] = []
    for match in _REPO_MENTION_RE.finditer(text):
        candidate = match.group(0).strip(".-")
        if not candidate or candidate.count("/") != 1:
            continue
        owner, name = candidate.split("/", 1)
        name = name.split("@", 1)[0]
        for suffix in (".git", ".wiki"):
            if name.endswith(suffix):
                name = name[:-len(suffix)]
        if not name or name.startswith(".") or name.rsplit(".", 1)[-1].lower() in _FILE_SUFFIXES:
            continue
        candidate = f"{owner}/{name}"
        if candidate.lower() in found:
            continue
        found.append(candidate)
        if len(found) >= limit:
            break
    return found


def _contributable_table(
    current_user: Optional[Dict[str, Any]],
    repos: Optional[List[str]],
) -> Optional[Dict[str, Any]]:
    """本账号对点名的仓库「碰不碰得了」，附带开关全景。

    审计 2027-01-01 的教训是选错仓比选错词更致命：在此之前，用户和 agent 只能
    写一次提交代码、撞上闸门，才知道「这个仓我们本来就不该碰」。这里把
    :func:`contributable_repos.describe` 的结果随响应带回去——判定（依据是
    GitHub 真实的 push 权限）、理由码、登录名是否解析到、以及可写清单是从哪来的
    （``api`` / ``env`` / ``disabled`` / ``error``）一次给全。
    没点名任何仓库时返回 None：不扫整个账号的仓库列表，也不编造结论。
    """
    cleaned = []
    for item in repos or []:
        if not isinstance(item, str):
            continue
        text = item.strip()
        if text and "/" in text and text not in cleaned:
            cleaned.append(text)
    if not cleaned:
        return None
    from src.web3_typo_hunter.core import contributable_repos

    # 登录名优先用产品里绑定的 GitHub 账号名（判定不依赖 token，显式传入即可），
    # 拿不到就让判定自己解析 —— 解析不到就 fail closed，跟闸门同一口径。
    login = None
    if current_user:
        login = _user_github_login(current_user)
    # 一次解析清单（有缓存时零成本），后面每个仓的 describe 都复用它：
    # 分仓各自再打一次 /user/repos 会翻几十页。
    writable = contributable_repos.list_writable_repos()
    results = [contributable_repos.describe(repo, login=login, writable=writable)
               for repo in cleaned]
    source = results[0]["writable_source"] if results else ""
    return {
        "login": results[0]["login"] if results else login,
        "writable_source": source,
        "tiers": contributable_repos.tiers(),
        "repos": [
            # ``repo`` 用调用方写下的原样拼写：前端要能把它回显给用户对账，
            # 判定用的是归一后的小写（GitHub 不区分大小写），但键不该被改写。
            # 注意 decision 自己也带 ``repo``，必须放在它之后覆盖，否则又变回小写。
            {**described["decision"], "repo": repo_text, "switches": {
                "login": described["login"],
                "writable_known": described["writable_known"],
                "writable_count": described["writable_count"],
                "writable_source": described["writable_source"],
            }}
            for repo_text, described in zip(cleaned, results)
        ],
    }


def _user_github_login(current_user: Dict[str, Any]) -> Optional[str]:
    """产品用户绑定的 GitHub 登录名（主账号优先）；没有绑定就是 None。"""
    try:
        accounts = _storage.list_github_accounts(current_user["user_id"]) or []
    except Exception:  # pragma: no cover - 账号表读不到时退回令牌解析
        return None
    for account in accounts:
        if account.get("is_primary") and account.get("username"):
            return str(account["username"])
    for account in accounts:
        if account.get("username"):
            return str(account["username"])
    return None


#: 「工作类型」的取值 —— 与 ``web3_typo_hunter`` 的 kinds 对齐，便于按类型
#: 统计产出（typo / bug / security / issue / translation / repo_analysis）。
def _workflow_kind(workflow: str, create_pr: bool) -> str:
    """把一次工作流折算成可统计的工作类型。

    只在**创建时**写一次：验收口径要能回答「哪类工作、被谁跑的」，而不是
    每改一次状态就换一个类型。``create_pr=False`` 一律是分析；开了 PR 的按
    工作流名区分，未知工作流回落到 ``analysis``，绝不编造类型。
    """
    if not create_pr:
        return "repo_analysis"
    name = (workflow or "").strip().lower()
    if name == "single_project":
        return "typo"
    if name == "batch_projects":
        return "batch"
    return "analysis"


def _serialize_task(task_id: str, task: Dict[str, Any]) -> WorkflowTaskResponse:
    result = task.get("result")
    error = task.get("error")
    return WorkflowTaskResponse(
        task_id=task_id,
        status=str(task.get("status", "queued")),
        created_at=str(task.get("created_at", utc_now_iso())),
        updated_at=str(task.get("updated_at", utc_now_iso())),
        result=result if isinstance(result, dict) else None,
        error=str(error) if error is not None else None,
        user_id=(str(task["user_id"]) if task.get("user_id") else None),
        kind=(str(task["kind"]) if task.get("kind") else None),
    )


@app.get("/api/v1/memory/summary")
async def memory_summary() -> Dict[str, Any]:
    """Real contribution-memory rollup for the console home page.

    Reads the same JSONL ledgers the agent uses (repo progress, PR memory,
    blocklist) so every number shown is a fact from our own history, never a
    fabricated marketing figure. Returns aggregate counts plus a small list of
    the repos we actually attempted.
    """
    from src.web3_typo_hunter.core import pr_memory, repo_blocklist, repo_progress

    progress_rows = repo_progress._read_jsonl(repo_progress.progress_path())
    attempted = repo_progress.attempted_repos()
    kinds: Dict[str, int] = {}
    stages: Dict[str, int] = {}
    for row in progress_rows:
        k = str(row.get("kind") or "")
        s = str(row.get("stage") or "")
        if k:
            kinds[k] = kinds.get(k, 0) + 1
        if s:
            stages[s] = stages.get(s, 0) + 1

    pr_rows = pr_memory._all_rows()
    pr_created = sum(1 for r in pr_rows if str(r.get("status")) == "created")
    pr_merged = sum(1 for r in pr_rows if str(r.get("status")) == "merged")
    pr_rejected = sum(
        1 for r in pr_rows if str(r.get("status")) in {"rejected", "blocked"}
    )

    recent = []
    for row in reversed(progress_rows[-20:]):
        if not row.get("repo"):
            continue
        recent.append({
            "repo": row.get("repo"),
            "kind": row.get("kind"),
            "stage": row.get("stage"),
            "note": row.get("note"),
            "findings": int(row.get("findings") or 0),
            "recorded_at": row.get("recorded_at"),
            "pr_url": row.get("pr_url"),
        })
        if len(recent) >= 6:
            break

    return {
        "success": True,
        "repos_touched": len(attempted),
        "attempted_repos": attempted[:20],
        "prs_created": pr_created,
        "prs_merged": pr_merged,
        "prs_rejected": pr_rejected,
        "blocked_repos": len(repo_blocklist.list_blocks()),
        "kinds": kinds,
        "stages": stages,
        "recent": recent,
        "policy": {
            "cooldown_days": pr_memory.REJECTION_COOLDOWN_DAYS,
            "max_pending_per_repo": pr_memory.MAX_PENDING_PRS_PER_REPO,
            "max_prs_per_day": pr_memory.DEFAULT_MAX_PRS_PER_DAY,
        },
    }
