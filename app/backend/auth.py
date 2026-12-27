"""GitHub OAuth authentication and JWT token management."""

import asyncio
import logging
import os
import time
from typing import Any, Dict, List, Optional

import httpx
import jwt
from fastapi import Depends, HTTPException, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from app.backend.models import AuthToken
from app.backend.storage import MySQLStorage

logger = logging.getLogger("typomaster.backend")

# JWT 配置
DEFAULT_JWT_SECRET = "typomaster-dev-secret-change-in-prod"
JWT_SECRET = os.getenv("JWT_SECRET", DEFAULT_JWT_SECRET)
JWT_ALGORITHM = "HS256"
JWT_EXPIRATION_SECONDS = int(os.getenv("JWT_EXPIRATION_SECONDS", "86400"))  # 24h

# GitHub OAuth 配置
GITHUB_CLIENT_ID = os.getenv("GITHUB_CLIENT_ID", "")
GITHUB_CLIENT_SECRET = os.getenv("GITHUB_CLIENT_SECRET", "")
GITHUB_OAUTH_AUTHORIZE_URL = "https://github.com/login/oauth/authorize"
GITHUB_OAUTH_TOKEN_URL = "https://github.com/login/oauth/access_token"
GITHUB_API_USER_URL = "https://api.github.com/user"

security_scheme = HTTPBearer(auto_error=False)

# GitHub is reached over a cross-border, intermittently slow edge. httpx's
# default timeout is *5 seconds total* (connect+read share it) with no retry, so
# one slow handshake used to fail the whole login with a raw 500 traceback
# (prod incident 2026-12-27). Separate connect/read budgets plus a small retry
# keep a hiccup from turning into "GitHub 登录不可用".
GITHUB_CONNECT_TIMEOUT = float(os.getenv("GITHUB_CONNECT_TIMEOUT", "5"))
GITHUB_READ_TIMEOUT = float(os.getenv("GITHUB_READ_TIMEOUT", "10"))
GITHUB_HTTP_RETRIES = max(1, int(os.getenv("GITHUB_HTTP_RETRIES", "3")))
# Total wall clock one GitHub call may spend. Retrying inside a slow edge must
# not multiply the budget: measured on prod 2026-12-27, the retry-plus-failover
# path took 57s, which is a dead login button however correct the retries are.
GITHUB_TOTAL_TIMEOUT = float(os.getenv("GITHUB_TOTAL_TIMEOUT", "20"))


def _github_timeout() -> httpx.Timeout:
    return httpx.Timeout(GITHUB_READ_TIMEOUT, connect=GITHUB_CONNECT_TIMEOUT)


def _github_remaining(deadline: float) -> float:
    return deadline - time.monotonic()


def _github_attempt_timeout(deadline: float) -> Optional[httpx.Timeout]:
    """Per-attempt timeout shrunk to what is left of the call's budget."""
    left = _github_remaining(deadline)
    if left <= 0:
        return None
    read = min(GITHUB_READ_TIMEOUT, left)
    return httpx.Timeout(read, connect=min(GITHUB_CONNECT_TIMEOUT, left))


def _github_edges(host: str) -> List[str]:
    """Backup IPs for when DNS/getaddrinfo hands us only an unreachable edge.

    ``GITHUB_EDGE_IPS=https://github.com=20.247.166.64,20.27.177.113;...``
    """
    edges: List[str] = []
    for chunk in os.getenv("GITHUB_EDGE_IPS", "").split(";"):
        if "=" not in chunk:
            continue
        name, _, ips = chunk.partition("=")
        if name.strip() != f"https://{host}":
            continue
        edges = [ip.strip() for ip in ips.split(",") if ip.strip()]
    return edges


async def _github_via_ip(client, method, url, host, ip, **kwargs):
    """Retry through a known-good edge, still validating github.com's cert."""
    parsed = httpx.URL(url)
    headers = dict(kwargs.pop("headers", {}) or {})
    headers["Host"] = host
    headers.setdefault("User-Agent", "typomaster")
    request = client.build_request(
        method.upper(),
        f"https://{ip}{parsed.raw_path.decode()}",
        headers=headers,
        **kwargs,
    )
    request.extensions["sni_hostname"] = host
    return await client.send(request)


async def _github_request(client: httpx.AsyncClient, method: str, url: str, **kwargs):
    """One GitHub call, retried on transport errors, then via backup edges.

    Only transport-level failures are retried (timeouts, refused/reset
    connections, TLS/DNS). A 4xx/5xx response is a real answer, returned as-is.
    When DNS pins github.com to an unreachable edge, ``GITHUB_EDGE_IPS`` lists
    IPs that do work, so the call fails over instead of failing the login.
    The whole call is bounded by ``GITHUB_TOTAL_TIMEOUT``: attempts and
    failovers take whatever is left, so a slow edge costs seconds, not a
    minute (prod measured 57s on the unbounded version, 2026-12-27).
    """
    host = httpx.URL(url).host
    deadline = time.monotonic() + GITHUB_TOTAL_TIMEOUT
    edges = _github_edges(host)
    last: Optional[BaseException] = None
    for attempt in range(GITHUB_HTTP_RETRIES):
        attempt_timeout = _github_attempt_timeout(deadline)
        if attempt_timeout is None:
            break
        try:
            return await getattr(client, method)(
                url, timeout=attempt_timeout, **kwargs
            )
        except httpx.TransportError as exc:
            last = exc
        # The pinned edge just failed, so fail over right away rather than
        # paying more timeouts on the same dead path (prod measured 3 dead
        # attempts at 23s each before any failover, 2026-12-27).
        for ip in edges:
            edge_timeout = _github_attempt_timeout(deadline)
            if edge_timeout is None:
                break
            try:
                resp = await _github_via_ip(
                    client, method, url, host, ip, timeout=edge_timeout, **kwargs
                )
            except httpx.TransportError as exc:
                last = exc
                continue
            logger.info("github failover host=%s edge=%s", host, ip)
            return resp
        if attempt + 1 < GITHUB_HTTP_RETRIES:
            await asyncio.sleep(
                min(0.5 * (2**attempt), max(0.0, _github_remaining(deadline)))
            )
    raise HTTPException(
        status_code=400,
        detail=(
            "无法连接 GitHub（网络超时或不可达），请稍后重试。"
            f"（{type(last).__name__ if last else 'unknown'}）"
        ),
    )


# 产品需要“代表用户创建/管理 PR”，因此默认申请 repo 权限。
# 想收紧可设 GITHUB_OAUTH_SCOPE=public_repo（只能对公开仓库写）或 read:user,user:email（只读）。
GITHUB_OAUTH_SCOPE = os.getenv("GITHUB_OAUTH_SCOPE", "read:user,user:email,repo")


def get_github_auth_url(state: str) -> str:
    """Generate GitHub OAuth authorization URL.

    Requests flexible scopes so the product can later open/manage PRs as the
    user. Callers may also pass ``scope`` explicitly to request less.
    """
    if not GITHUB_CLIENT_ID:
        raise HTTPException(status_code=500, detail="GITHUB_CLIENT_ID is not configured")
    return (
        f"{GITHUB_OAUTH_AUTHORIZE_URL}"
        f"?client_id={GITHUB_CLIENT_ID}"
        f"&state={state}"
        f"&scope={GITHUB_OAUTH_SCOPE}"
    )


async def exchange_github_code(code: str) -> str:
    """Exchange GitHub OAuth code for access token."""
    async with httpx.AsyncClient(timeout=_github_timeout()) as client:
        resp = await _github_request(
            client,
            "post",
            GITHUB_OAUTH_TOKEN_URL,
            json={
                "client_id": GITHUB_CLIENT_ID,
                "client_secret": GITHUB_CLIENT_SECRET,
                "code": code,
            },
            headers={"Accept": "application/json"},
        )
        try:
            data = resp.json()
        except ValueError:
            raise HTTPException(
                status_code=400,
                detail="GitHub OAuth 返回了无法解析的响应，请稍后重试",
            )
        access_token = data.get("access_token")
        if not access_token:
            raise HTTPException(status_code=400, detail=f"GitHub OAuth failed: {data.get('error_description', 'unknown error')}")
        return access_token


async def get_github_token_scopes(access_token: str) -> List[str]:
    """Return the scopes GitHub granted to this token (from X-OAuth-Scopes)."""
    async with httpx.AsyncClient(timeout=_github_timeout()) as client:
        resp = await _github_request(
            client,
            "get",
            GITHUB_API_USER_URL,
            headers={"Authorization": f"Bearer {access_token}", "Accept": "application/json"},
        )
        raw = resp.headers.get("X-OAuth-Scopes", "")
        return [s.strip() for s in raw.split(",") if s.strip()]


async def get_github_user_info(access_token: str) -> Dict[str, Any]:
    """Fetch GitHub user profile using access token."""
    async with httpx.AsyncClient(timeout=_github_timeout()) as client:
        resp = await _github_request(
            client,
            "get",
            GITHUB_API_USER_URL,
            headers={
                "Authorization": f"Bearer {access_token}",
                "Accept": "application/json",
            },
        )
        if resp.status_code != 200:
            raise HTTPException(status_code=400, detail="Failed to fetch GitHub user info")
        user_data = resp.json()

        # Try to fetch primary email if not public
        email = user_data.get("email")
        if not email:
            try:
                email_resp = await _github_request(
                    client,
                    "get",
                    "https://api.github.com/user/emails",
                    headers={
                        "Authorization": f"Bearer {access_token}",
                        "Accept": "application/json",
                    },
                )
                if email_resp.status_code == 200:
                    emails = email_resp.json()
                    primary = next((e for e in emails if e.get("primary")), None)
                    if primary:
                        email = primary.get("email")
            except Exception:
                pass

        return {
            "github_id": user_data["id"],
            "username": user_data["login"],
            "display_name": user_data.get("name") or user_data["login"],
            "avatar_url": user_data.get("avatar_url", ""),
            "email": email,
            "bio": user_data.get("bio"),
        }


JWT_REFRESH_EXPIRATION_SECONDS = int(
    os.getenv("JWT_REFRESH_EXPIRATION_SECONDS", "1209600")  # 14 天
)


def create_jwt_token(user_id: str, username: str) -> str:
    """Create a short-lived access JWT for the given user."""
    now = int(time.time())
    payload = {
        "user_id": user_id,
        "username": username,
        "type": "access",
        "iat": now,
        "exp": now + JWT_EXPIRATION_SECONDS,
    }
    return jwt.encode(payload, JWT_SECRET, algorithm=JWT_ALGORITHM)


def _refresh_secret() -> str:
    """Refresh tokens are signed with a distinct derived key, so an access
    token can never be replayed as a refresh token (and vice versa)."""
    import hashlib

    return hashlib.sha256(f"{JWT_SECRET}:refresh".encode("utf-8")).hexdigest()


def create_refresh_token(user_id: str, username: str) -> str:
    """Create a longer-lived refresh JWT (used to mint new access tokens)."""
    now = int(time.time())
    payload = {
        "user_id": user_id,
        "username": username,
        "type": "refresh",
        "iat": now,
        "exp": now + JWT_REFRESH_EXPIRATION_SECONDS,
    }
    return jwt.encode(payload, _refresh_secret(), algorithm=JWT_ALGORITHM)


def verify_refresh_token(token: str) -> Optional[Dict[str, Any]]:
    """Verify a refresh JWT. Returns payload or None."""
    try:
        payload = jwt.decode(token, _refresh_secret(), algorithms=[JWT_ALGORITHM])
    except (jwt.ExpiredSignatureError, jwt.InvalidTokenError):
        return None
    if payload.get("type") != "refresh":
        return None
    return payload


def environment_warnings() -> List[str]:
    """Non-fatal configuration warnings surfaced to operators."""
    warnings: List[str] = []
    if JWT_SECRET == DEFAULT_JWT_SECRET:
        warnings.append(
            "JWT_SECRET is the insecure default; anyone can forge login tokens. Set it in production."
        )
    from app.backend.token_cipher import encryption_available

    if not encryption_available():
        warnings.append(
            "GITHUB_TOKEN_ENCRYPTION_KEY is not set; user GitHub tokens cannot be stored."
        )
    return warnings


def verify_jwt_token(token: str) -> Optional[Dict[str, Any]]:
    """Verify and decode a JWT token. Returns payload or None."""
    try:
        payload = jwt.decode(token, JWT_SECRET, algorithms=[JWT_ALGORITHM])
    except (jwt.ExpiredSignatureError, jwt.InvalidTokenError):
        return None
    # Refresh tokens use a different key, but reject them explicitly too, so
    # an access-token endpoint can never accept a refresh token.
    if payload.get("type", "access") != "access":
        return None
    return payload


async def get_current_user(
    request: Request,
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(security_scheme),
) -> Optional[Dict[str, Any]]:
    """FastAPI dependency: extract and verify current user from JWT.

    Returns None if no token provided (anonymous access).
    Raises 401 if token is invalid/expired.
    """
    if credentials is None:
        return None
    payload = verify_jwt_token(credentials.credentials)
    if payload is None:
        raise HTTPException(status_code=401, detail="Invalid or expired token")
    storage: MySQLStorage = request.app.state.storage
    user = await asyncio.to_thread(storage.get_user_by_id, payload["user_id"])
    if user is None or not user.get("is_active", False):
        raise HTTPException(status_code=401, detail="User not found or inactive")
    return user


async def load_user_github_token(storage: MySQLStorage, user_id: str) -> Optional[str]:
    """Load and decrypt a user's GitHub token. None means 're-authorize'."""
    from app.backend.token_cipher import decrypt_token

    encrypted = await asyncio.to_thread(storage.get_user_github_token, user_id)
    return decrypt_token(encrypted)


async def require_login(
    current_user: Optional[Dict[str, Any]] = Depends(get_current_user),
) -> Dict[str, Any]:
    """FastAPI dependency: require authenticated user (401 if anonymous)."""
    if current_user is None:
        raise HTTPException(status_code=401, detail="Login required")
    return current_user


def require_admin(
    current_user: Dict[str, Any] = Depends(require_login),
) -> Dict[str, Any]:
    """FastAPI dependency: a logged-in user whose GitHub login is an admin.

    Control-plane endpoints (MCP install, permission matrix, SQL execution)
    can spawn processes or widen permissions for the whole service, so a mere
    login is not enough. ``TYPOMASTER_ADMIN_LOGINS`` is a comma-separated
    allowlist of GitHub usernames; when it is unset the endpoints are
    **administrators-only by absence** — nobody can call them, which is the
    safe default for a service whose control plane was previously anonymous.
    """
    allowlist = {
        item.strip().lower()
        for item in os.getenv("TYPOMASTER_ADMIN_LOGINS", "").split(",")
        if item.strip()
    }
    login = str(current_user.get("username") or "").strip().lower()
    if not allowlist:
        raise HTTPException(
            status_code=403,
            detail="Admin access is not configured (set TYPOMASTER_ADMIN_LOGINS)",
        )
    if login not in allowlist:
        raise HTTPException(status_code=403, detail="Admin access required")
    return current_user
