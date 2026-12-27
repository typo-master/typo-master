"""
GitHub App 的 user-to-server token 流程。

为什么值得支持：GitHub App 是**最小权限**的授权方式——
- 权限精确到 ``contents`` / ``pull_requests``（读写分开）；
- 可限定安装到哪些仓库；
- user access token 默认 **8 小时**过期，配 refresh token（6 个月）可续。

流程（官方文档）：
1. 用户点“用 GitHub App 登录/安装”：跳到
   ``https://github.com/login/oauth/authorize?client_id=<app_client_id>&state=...``
2. 回调带 ``code``，用 ``client_id`` + ``client_secret`` 换
   ``access_token``（+ 若开启了过期，则同时给 ``refresh_token`` 和 ``expires_in``）。
3. 过期后调 ``POST /login/oauth/access_token`` 带 ``grant_type=refresh_token``，
   ``refresh_token`` 换新的 access_token（refresh_token 可能轮换，需回写）。

与 OAuth App 的区别：App 的授权**不受 scope 影响**，能力由 App 在 GitHub 后台
声明的 permissions 决定。
"""

from __future__ import annotations

import os
import time
from typing import Any, Dict, Optional

import httpx

from app.backend.auth import _github_request, _github_timeout

GITHUB_OAUTH_TOKEN_URL = "https://github.com/login/oauth/access_token"
GITHUB_APP_AUTHORIZE_URL = "https://github.com/login/oauth/authorize"

GITHUB_APP_CLIENT_ID = os.getenv("GITHUB_APP_CLIENT_ID", "")
GITHUB_APP_CLIENT_SECRET = os.getenv("GITHUB_APP_CLIENT_SECRET", "")
# 只申请身份 + 离线刷新；权限由 App 的安装权限控制，不靠 scope。
GITHUB_APP_SCOPE = os.getenv("GITHUB_APP_SCOPE", "read:user")


def app_configured() -> bool:
    return bool(GITHUB_APP_CLIENT_ID and GITHUB_APP_CLIENT_SECRET)


def get_app_auth_url(state: str) -> str:
    """GitHub App 的授权入口（与 OAuth App 同一个 authorize 端点）。"""
    if not GITHUB_APP_CLIENT_ID:
        raise ValueError("GITHUB_APP_CLIENT_ID is not configured")
    return (
        f"{GITHUB_APP_AUTHORIZE_URL}"
        f"?client_id={GITHUB_APP_CLIENT_ID}"
        f"&state={state}"
        f"&scope={GITHUB_APP_SCOPE}"
    )


async def exchange_app_code(code: str) -> Dict[str, Any]:
    """用 App 的 code 换取 user access token（可能带 refresh_token）。"""
    if not app_configured():
        raise ValueError("GitHub App is not configured")
    async with httpx.AsyncClient(timeout=_github_timeout()) as client:
        resp = await _github_request(
            client,
            "post",
            GITHUB_OAUTH_TOKEN_URL,
            data={
                "client_id": GITHUB_APP_CLIENT_ID,
                "client_secret": GITHUB_APP_CLIENT_SECRET,
                "code": code,
            },
            headers={"Accept": "application/json"},
        )
        data = resp.json()
    access_token = data.get("access_token")
    if not access_token:
        raise ValueError(data.get("error_description") or "GitHub App token exchange failed")
    return {
        "access_token": access_token,
        "refresh_token": data.get("refresh_token"),
        "expires_in": int(data["expires_in"]) if data.get("expires_in") else None,
        "scope": data.get("scope", ""),
    }


async def refresh_user_token(refresh_token: str) -> Dict[str, Any]:
    """用 refresh token 换一个新的 user access token（refresh token 可能轮换）。"""
    if not app_configured():
        raise ValueError("GitHub App is not configured")
    async with httpx.AsyncClient(timeout=_github_timeout()) as client:
        resp = await _github_request(
            client,
            "post",
            GITHUB_OAUTH_TOKEN_URL,
            data={
                "client_id": GITHUB_APP_CLIENT_ID,
                "client_secret": GITHUB_APP_CLIENT_SECRET,
                "grant_type": "refresh_token",
                "refresh_token": refresh_token,
            },
            headers={"Accept": "application/json"},
        )
        data = resp.json()
    access_token = data.get("access_token")
    if not access_token:
        raise ValueError(data.get("error_description") or "refresh failed")
    return {
        "access_token": access_token,
        "refresh_token": data.get("refresh_token", refresh_token),
        "expires_in": int(data["expires_in"]) if data.get("expires_in") else None,
        "scope": data.get("scope", ""),
    }


async def revoke_user_grant(client_id: str, client_secret: str, token: str) -> bool:
    """Revoke an OAuth App / GitHub App user grant (the token) at GitHub.

    Calls ``DELETE /applications/{client_id}/grant`` with the app's basic-auth
    credentials. Returns True on success (or already-revoked). Never logs the
    token. On network failure returns False so the caller can still clear local
    state.
    """
    if not (client_id and client_secret and token):
        return False
    import base64

    basic = base64.b64encode(f"{client_id}:{client_secret}".encode("utf-8")).decode("ascii")
    async with httpx.AsyncClient(timeout=20.0) as client:
        try:
            resp = await client.request(
                "DELETE",
                f"https://api.github.com/applications/{client_id}/grant",
                headers={
                    "Authorization": f"Basic {basic}",
                    "Accept": "application/vnd.github+json",
                    "X-GitHub-Api-Version": "2022-11-28",
                },
                json={"access_token": token},
            )
        except httpx.HTTPError:
            return False
    # 204 = revoked; 404 = already revoked/nonexistent.
    return resp.status_code in {204, 404}


def revoke_app_user_token(client_id: str, client_secret: str, token: str) -> bool:
    """Revoke a GitHub App *user-to-server* token."""
    if not (client_id and client_secret and token):
        return False
    import base64

    basic = base64.b64encode(f"{client_id}:{client_secret}".encode("utf-8")).decode("ascii")
    try:
        import httpx as _h

        with _h.Client(timeout=20.0) as client:
            resp = client.request(
                "DELETE",
                f"https://api.github.com/applications/{client_id}/token",
                headers={
                    "Authorization": f"Basic {basic}",
                    "Accept": "application/vnd.github+json",
                    "X-GitHub-Api-Version": "2022-11-28",
                },
                json={"access_token": token},
            )
        return resp.status_code in {204, 404}
    except Exception:  # noqa: BLE001
        return False


def expiry_iso(expires_in: Optional[int]) -> Optional[str]:
    """把 expires_in（秒）换算成 ISO 时间，便于落库判断是否过期。"""
    if not expires_in:
        return None
    from datetime import datetime, timedelta, timezone

    return (datetime.now(timezone.utc) + timedelta(seconds=int(expires_in))).isoformat()


def is_expired(expires_at: Optional[str]) -> bool:
    """token 是否已过期（expires_at 为空视为长期有效）。"""
    if not expires_at:
        return False
    from datetime import datetime, timezone

    try:
        parsed = datetime.fromisoformat(str(expires_at).replace("Z", "+00:00"))
    except ValueError:
        return False
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return datetime.now(timezone.utc) >= parsed


__all__ = [
    "app_configured",
    "get_app_auth_url",
    "exchange_app_code",
    "refresh_user_token",
    "expiry_iso",
    "is_expired",
    "revoke_user_grant",
    "revoke_app_user_token",
    "GITHUB_APP_SCOPE",
]
