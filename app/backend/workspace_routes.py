"""Product workspaces: upload a project, run it in a remote sandbox, read it back.

These routes are the user-facing half of the sandbox. They differ from
``/api/v1/sandbox/*`` (operator-only, admin-gated) in three ways:

* **Any logged-in user** can create and run their own workspace, but only
  theirs — every read and write is filtered by ``user_id`` from the JWT.
* **No arbitrary argv.** The command goes through ``parse_command``, which only
  accepts toolchain invocations (python/pytest/node/go/…); shell operators and
  path-style executables are refused.
* **Files travel with the job.** The uploaded archive is unpacked host-side
  into a staging dir (with the same member/budget checks a worker applies),
  encoded into the job body, and materialised by the worker inside its own
  work dir. No shared filesystem, no mount from user content.

Uploads are multipart; everything else is small JSON. The archive bytes are
read fully and parsed in memory (``zipfile``/``tarfile``) because the sizes are
capped — a streaming uploader would add surface without changing what a user
can do.
"""
from __future__ import annotations

import threading
import time

import asyncio
import os
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile
from pydantic import BaseModel, Field

from app.backend.auth import require_login
from app.backend.workspaces import (
    DEFAULT_RUN_TIMEOUT,
    MAX_UPLOAD_BYTES,
    WorkspaceError,
    get_workspace_store,
    public_workspace,
)

router = APIRouter(prefix="/api/v1/workspaces", tags=["workspaces"])


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, "").strip() or default)
    except ValueError:
        return default


# A simple per-user, per-bucket sliding window in front of the routes that do
# real work (upload unpack, run submission). The service has no global limiter,
# and the sandbox surface is open to every logged-in user: without this, a
# scripted client can hammer the 8 MB upload path or the queue as fast as the
# process accepts requests, ahead of the per-user quotas inside the store.
_RATE_LIMITS = {
    "create": _env_int("TYPOMASTER_WORKSPACE_CREATE_PER_HOUR", 30),
    "run": _env_int("TYPOMASTER_WORKSPACE_RUN_PER_HOUR", 60),
    "general": _env_int("TYPOMASTER_WORKSPACE_REQ_PER_MINUTE", 60),
}
_RATE_WINDOW_SECONDS = {
    "create": 3600.0, "run": 3600.0, "general": 60.0,
}
_RATE_LOCK = threading.Lock()
_RATE_BUCKETS: Dict[tuple, List[float]] = {}


def _rate_limit(user_id: str, bucket: str) -> None:
    """Refuse with 429 when this user exceeded ``bucket``'s window."""
    limit = _RATE_LIMITS.get(bucket, 0)
    if limit <= 0:
        return
    window = _RATE_WINDOW_SECONDS[bucket]
    now = time.monotonic()
    key = (bucket, str(user_id))
    with _RATE_LOCK:
        if len(_RATE_BUCKETS) > 4096:
            for stale in list(_RATE_BUCKETS):
                if not _RATE_BUCKETS[stale]:
                    _RATE_BUCKETS.pop(stale, None)
        events = [t for t in _RATE_BUCKETS.get(key, []) if now - t <= window]
        if len(events) >= limit:
            raise HTTPException(
                status_code=429,
                detail=f"too many requests ({limit} per "
                       f"{int(window // 60) or 1} min); slow down")
        events.append(now)
        _RATE_BUCKETS[key] = events


def _store():
    store = get_workspace_store()
    if store is None:
        raise HTTPException(status_code=503, detail="workspaces are not enabled")
    return store


def _staging_root() -> str:
    """Where host-side upload staging lives (already on the service's data dir)."""
    return os.getenv("TYPOMASTER_WORKSPACE_DIR") or os.path.join(
        os.getenv("TYPOMASTER_SANDBOX_STATE_DIR")
        or os.path.join(os.getenv("TYPOMASTER_DATA_DIR") or "/var/lib/typomaster", "sandbox"),
        "workspaces",
    )


class RunRequest(BaseModel):
    command: str = Field(min_length=1, max_length=4000)
    timeout: Optional[float] = Field(default=None, ge=5, le=1800)
    artifacts: Optional[List[str]] = None


@router.post("")
async def create_workspace(
    file: UploadFile = File(...),
    name: str = Form(default=""),
    current_user: Dict[str, Any] = Depends(require_login),
) -> Dict[str, Any]:
    """Unpack an uploaded archive into a workspace owned by the caller.

    The archive is read fully (the size cap is checked before and after read),
    validated member by member, and staged. Nothing is executed yet — a run is
    a separate, explicit call.
    """
    _rate_limit(current_user["user_id"], "create")
    store = _store()
    payload = await file.read()
    if len(payload) > MAX_UPLOAD_BYTES:
        raise HTTPException(
            status_code=413,
            detail=f"upload exceeds {MAX_UPLOAD_BYTES // (1024 * 1024)} MB",
        )
    try:
        workspace = await asyncio.to_thread(
            store.create,
            user_id=current_user["user_id"],
            name=name or file.filename or "workspace",
            payload=payload,
            filename=file.filename or "",
        )
    except WorkspaceError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"workspace": public_workspace(workspace)}


@router.get("")
async def list_workspaces(
    limit: int = 50,
    current_user: Dict[str, Any] = Depends(require_login),
) -> Dict[str, Any]:
    _rate_limit(current_user["user_id"], "general")
    store = _store()
    rows = await asyncio.to_thread(
        store.list_for_user, current_user["user_id"], min(max(1, limit), 100)
    )
    return {"workspaces": [public_workspace(ws) for ws in rows]}


@router.get("/{workspace_id}")
async def get_workspace(
    workspace_id: str,
    current_user: Dict[str, Any] = Depends(require_login),
) -> Dict[str, Any]:
    store = _store()
    workspace = await asyncio.to_thread(store.get, workspace_id)
    if workspace is None or workspace.user_id != current_user["user_id"]:
        raise HTTPException(status_code=404, detail="workspace not found")
    # Pull fresh state before answering, so a poll right after the worker
    # reports never shows a stale "running".
    if workspace.status in {"queued", "running"}:
        try:
            await asyncio.to_thread(store.sync_once)
            workspace = await asyncio.to_thread(store.get, workspace_id) or workspace
        except Exception:  # noqa: BLE001 - a poll must still answer
            pass
    return {"workspace": public_workspace(workspace)}


@router.post("/{workspace_id}/run")
async def run_workspace(
    workspace_id: str,
    request: RunRequest,
    current_user: Dict[str, Any] = Depends(require_login),
) -> Dict[str, Any]:
    """Submit the command as a signed job and hand it to the worker queue."""
    _rate_limit(current_user["user_id"], "run")
    store = _store()
    try:
        workspace = await asyncio.to_thread(
            store.submit_run,
            workspace_id,
            user_id=current_user["user_id"],
            command=request.command,
            timeout=request.timeout or DEFAULT_RUN_TIMEOUT,
            artifacts=request.artifacts,
        )
    except WorkspaceError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"workspace": public_workspace(workspace)}


@router.post("/{workspace_id}/cancel")
async def cancel_workspace(
    workspace_id: str,
    current_user: Dict[str, Any] = Depends(require_login),
) -> Dict[str, Any]:
    store = _store()
    try:
        workspace = await asyncio.to_thread(
            store.cancel, workspace_id, current_user["user_id"]
        )
    except WorkspaceError as exc:
        status = 404 if "not found" in str(exc) else 409
        raise HTTPException(status_code=status, detail=str(exc)) from exc
    return {"workspace": public_workspace(workspace)}


@router.delete("/{workspace_id}")
async def delete_workspace(
    workspace_id: str,
    current_user: Dict[str, Any] = Depends(require_login),
) -> Dict[str, Any]:
    store = _store()
    try:
        await asyncio.to_thread(store.delete, workspace_id, current_user["user_id"])
    except WorkspaceError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return {"ok": True}


@router.get("/-/runners")
async def available_runners(
    current_user: Dict[str, Any] = Depends(require_login),
) -> Dict[str, Any]:
    """Liveness of the worker fleet, for the page's "is anyone listening?" line.

    Deliberately does not expose tokens, fingerprints or job contents — only
    how many workers could take a job right now.
    """
    from app.backend import sandbox_routes as sandbox_routes_module

    tokens = sandbox_routes_module._tokens
    hello = sandbox_routes_module._worker_hello
    import time

    now = time.time()
    alive = 0
    fleet: list[dict] = []
    for record in tokens.list_workers():
        if record.get("revoked"):
            continue
        hello_record = hello.get(record["worker_id"], {})
        seen = hello_record.get("last_seen")
        is_alive = bool(seen) and now - seen < 300
        if is_alive:
            alive += 1
        fleet.append({
            "label": record.get("label") or "",
            "alive": is_alive,
            "capabilities": hello_record.get("capabilities") or [],
            "version": hello_record.get("version"),
        })
    return {
        "workers": alive,
        # Per-worker rows so the page can show what each can actually run
        # (capabilities) and which version it is; no tokens, no job contents.
        "fleet": fleet,
        "queue": sandbox_routes_module._queue.stats(),
    }
