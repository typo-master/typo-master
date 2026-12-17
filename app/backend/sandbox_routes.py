"""HTTP surface of the sandbox control plane.

Two audiences, two auth models:

* **workers** authenticate with a per-worker bearer token (`Authorization: Bearer
  asbx_…`) and use the claim / heartbeat / result endpoints. A compromised worker
  learns only its own jobs.
* **operators** authenticate as an admin user (`require_admin`) to issue and
  revoke worker tokens, submit a job, or read its result.

No endpoint here executes anything: that happens on the worker, which is the
whole point of separating the sandbox into its own deployable component.
"""
from __future__ import annotations

import json
import os
from typing import Any, Dict, Optional

from fastapi import APIRouter, Depends, Header, HTTPException
from pydantic import BaseModel, Field

from app.backend.auth import require_admin
from app.backend.sandbox_control import (
    DEFAULT_LEASE_SECONDS,
    SandboxJobQueue,
    RunnerTokenStore,
)

router = APIRouter(prefix="/api/v1/sandbox", tags=["sandbox"])

# State lives under the deploy's writable data dir so a restart keeps the queue
# and worker tokens. The default follows TYPOMASTER_DATA_DIR when set.
_state_dir = (
    os.getenv("TYPOMASTER_SANDBOX_STATE_DIR")
    or os.path.join(os.getenv("TYPOMASTER_DATA_DIR") or "/var/lib/typomaster", "sandbox")
)
_queue = SandboxJobQueue(persist_path=os.path.join(_state_dir, "queue.json"))
_tokens = RunnerTokenStore(persist_path=os.path.join(_state_dir, "runners.json"))


def _worker_from_header(authorization: Optional[str] = Header(default=None)) -> Dict[str, Any]:
    scheme, _, token = (authorization or "").partition(" ")
    if scheme.lower() != "bearer" or not token:
        raise HTTPException(status_code=401, detail="runner token required")
    record = _tokens.validate(token.strip())
    if record is None:
        raise HTTPException(status_code=401, detail="invalid or revoked runner token")
    return record


# --------------------------------------------------------------------------- #
# worker endpoints (per-worker bearer token)
# --------------------------------------------------------------------------- #


class ClaimRequest(BaseModel):
    worker_id: str = ""
    poll_seconds: float = 0.0


@router.post("/jobs/claim")
async def claim_job(request: ClaimRequest, worker: Dict[str, Any] = Depends(_worker_from_header)):
    # Long-poll: a worker may wait, but the request must not hold a thread for
    # minutes. Poll in short slices so a disconnect is noticed quickly.
    import asyncio

    from fastapi import Response

    budget = max(0.0, min(float(request.poll_seconds or 0.0), 25.0))
    deadline = asyncio.get_event_loop().time() + budget
    while True:
        job = _queue.claim(request.worker_id or worker["worker_id"])
        if job is not None:
            return {"job": job.to_worker()}
        if asyncio.get_event_loop().time() >= deadline:
            # No work: an explicit 204, which the runner treats as "poll again".
            return Response(status_code=204)
        await asyncio.sleep(0.5)


class HeartbeatRequest(BaseModel):
    worker_id: str = ""


@router.post("/jobs/{job_id}/heartbeat")
async def heartbeat(job_id: str, request: HeartbeatRequest,
                    worker: Dict[str, Any] = Depends(_worker_from_header)):
    directive = _queue.heartbeat(job_id, request.worker_id or worker["worker_id"])
    if directive is None:
        raise HTTPException(status_code=404, detail="job not leased to this worker")
    return {"ok": True, "directive": directive}


class ResultRequest(BaseModel):
    job_id: str
    ok: bool
    returncode: int
    stdout: str = ""
    stderr: str = ""
    timed_out: bool = False
    sandboxed: bool = True
    error: Optional[str] = None
    # Files the job asked to be sent back (path -> {"text": ...}); capped by the
    # worker, and re-capped here so a rogue worker cannot inflate the store.
    artifacts: Dict[str, Any] = Field(default_factory=dict)


_MAX_RESULT_BYTES = 4_000_000


@router.post("/jobs/{job_id}/result")
async def report_result(job_id: str, request: ResultRequest,
                        worker: Dict[str, Any] = Depends(_worker_from_header)):
    payload = request.model_dump()
    if len(json.dumps(payload, ensure_ascii=False).encode("utf-8")) > _MAX_RESULT_BYTES:
        raise HTTPException(status_code=413, detail="result too large")
    if not _queue.finish(job_id, payload):
        raise HTTPException(status_code=404, detail="unknown job")
    return {"ok": True}


# --------------------------------------------------------------------------- #
# operator endpoints (admin user)
# --------------------------------------------------------------------------- #


class BootstrapRequest(BaseModel):
    """A short, single-use enrolment code (issued by an admin) exchanged for a
    runner token. An admin never has to copy a long-lived token onto a machine."""

    code: str = Field(min_length=8, max_length=128)
    label: str = Field(default="", max_length=128)


class IssueTokenRequest(BaseModel):
    label: str = Field(min_length=1, max_length=128)


@router.post("/runners")
async def issue_runner_token(request: IssueTokenRequest,
                             _admin: Dict[str, Any] = Depends(require_admin)):
    token = _tokens.issue(request.label)
    # The token is returned exactly once; only its fingerprint is kept.
    return {"token": token, "label": request.label,
            "note": "store this now; it is not recoverable"}


_bootstrap: Dict[str, Dict[str, Any]] = {}
_BOOTSTRAP_TTL_SECONDS = 900.0


@router.post("/bootstrap")
async def create_bootstrap_code(_admin: Dict[str, Any] = Depends(require_admin)):
    """Issue a one-time code; the operator pastes it on the worker instead of a
    token. It expires in 15 minutes and works once."""
    import secrets
    import time

    code = secrets.token_urlsafe(16)
    _bootstrap[code] = {"created": time.time()}
    return {"code": code, "expires_in": _BOOTSTRAP_TTL_SECONDS,
            "note": "single use; the worker exchanges it for a token"}


@router.post("/enrol")
async def enrol_runner(request: BootstrapRequest):
    """Unauthenticated: the code *is* the credential, and it is single-use."""
    import time

    record = _bootstrap.pop(request.code, None)
    if record is None or time.time() - record["created"] > _BOOTSTRAP_TTL_SECONDS:
        raise HTTPException(status_code=401, detail="invalid or expired bootstrap code")
    token = _tokens.issue(request.label or "auto-enrolled")
    return {"token": token, "label": request.label}


_worker_hello: Dict[str, Dict[str, Any]] = {}


@router.post("/runners/hello")
async def runner_hello(payload: Dict[str, Any],
                       worker: Dict[str, Any] = Depends(_worker_from_header)):
    """Liveness + capability report from a worker (authenticated as that worker)."""
    import time

    runtime_id = str(payload.get("worker_id") or "")
    if runtime_id:
        _tokens.bind_runtime_id(worker["worker_id"], runtime_id)
    _worker_hello[worker["worker_id"]] = {**payload, "last_seen": time.time()}
    return {"ok": True}


@router.get("/runners")
async def list_runners(_admin: Dict[str, Any] = Depends(require_admin)):
    import time

    now = time.time()
    runners = []
    for record in _tokens.list_workers():
        hello = _worker_hello.get(record["worker_id"], {})
        seen = hello.get("last_seen")
        runners.append({
            **record,
            # A worker that has not said hello in 5 minutes is not trusted to
            # take work; the queue does not lease to it either (per-worker lease).
            "alive": bool(seen) and now - seen < 300,
            "last_seen_seconds": round(now - seen) if seen else None,
            "version": hello.get("version"),
            "bwrap_version": hello.get("bwrap_version"),
            "concurrency": hello.get("concurrency"),
            "sandbox_available": hello.get("sandbox_available"),
        })
    return {"runners": runners, "queue": _queue.stats()}


@router.delete("/runners/{worker_id}")
async def revoke_runner(worker_id: str, _admin: Dict[str, Any] = Depends(require_admin)):
    if not _tokens.revoke(worker_id):
        raise HTTPException(status_code=404, detail="unknown worker")
    return {"ok": True}


class SubmitJobRequest(BaseModel):
    argv: list[str] = Field(min_length=1, max_length=64)
    policy: Dict[str, Any] = Field(default_factory=dict)
    env: Dict[str, str] = Field(default_factory=dict)
    work_subdir: str = ""
    # Globs (relative to the work dir) whose contents come back with the result.
    artifacts: list[str] = Field(default_factory=list, max_length=32)
    lease_seconds: float = DEFAULT_LEASE_SECONDS


@router.post("/jobs")
async def submit_job(request: SubmitJobRequest,
                     _admin: Dict[str, Any] = Depends(require_admin)):
    job = _queue.enqueue(
        argv=request.argv, policy=request.policy, env=request.env,
        work_subdir=request.work_subdir, artifacts=request.artifacts,
        lease_seconds=request.lease_seconds,
    )
    return {"job_id": job.id, "state": job.state}


@router.get("/jobs/{job_id}")
async def get_job(job_id: str, _admin: Dict[str, Any] = Depends(require_admin)):
    job = _queue.get(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="unknown job")
    return {"job_id": job.id, "state": job.state, "result": job.result,
            "worker_id": job.worker_id}


@router.post("/jobs/{job_id}/cancel")
async def cancel_job(job_id: str, _admin: Dict[str, Any] = Depends(require_admin)):
    outcome = _queue.cancel(job_id)
    if outcome is None:
        raise HTTPException(status_code=404, detail="unknown job")
    return {"ok": True, "outcome": outcome}


@router.get("/health")
async def queue_health():
    """Unauthenticated liveness for the worker's connectivity check."""
    return {"ok": True, "queue": _queue.stats()}
