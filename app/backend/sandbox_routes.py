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
import threading
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, Header, HTTPException
from pydantic import BaseModel, Field

from app.backend.auth import require_admin
from app.backend.sandbox_control import (
    DEFAULT_LEASE_SECONDS,
    SandboxJobQueue,
    RunnerTokenStore,
)
from src.agent_framework.logger import get_logger

logger = get_logger(__name__)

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
    # The raw token is needed to derive the per-worker signing key. It is used
    # for this request only and never stored or logged.
    return {**record, "_token": token.strip()}


def _start_sweeper() -> None:
    """Requeue dead leases on a timer, independent of claim traffic."""
    import asyncio
    import threading

    def loop() -> None:
        try:
            asyncio.run(_sweeper_forever())
        except Exception:  # pragma: no cover - defensive
            pass

    async def _sweeper_forever() -> None:
        from app.backend import workspaces as _workspaces

        while True:
            try:
                await asyncio.to_thread(_queue.sweep)
                await asyncio.to_thread(_queue.prune)
                store = _workspaces.get_workspace_store()
                if store is not None:
                    await asyncio.to_thread(store.sync_once)
            except Exception:  # pragma: no cover - a sweep must not die
                pass
            await asyncio.sleep(30)

    threading.Thread(target=loop, daemon=True, name="sbx-sweeper").start()


_start_sweeper()


def _kick_workspace_sync() -> None:
    """Tell the workspace layer a job reached a terminal state.

    Best-effort and synchronous-free: the sync itself does not raise, and the
    worker must get `{"ok": true}` even if the mirror write fails.
    """
    try:
        from app.backend import workspaces as _workspaces

        _workspaces.kick_sync()
    except Exception:  # pragma: no cover - mirroring must never break the worker
        pass


# --------------------------------------------------------------------------- #
# worker endpoints (per-worker bearer token)
# --------------------------------------------------------------------------- #

# A claim that returns immediately (work found, or a 0-second probe) is cheap
# for one well-behaved worker and abusive at a high rate: a stolen token could
# spin claim to exhaust CPU and churn the queue. Claims are metered per worker
# (the token identity), with a generous burst so normal polling never trips it.
_CLAIM_LOCK = threading.Lock()
_CLAIM_BUCKET: Dict[str, List[float]] = {}
_CLAIM_PER_MINUTE = float(os.getenv("SANDBOX_CLAIMS_PER_MINUTE", "240"))
_CLAIM_MAX_BUCKETS = 4096


def _claim_allowed(worker_id: str) -> bool:
    """Token-bucket per worker. Thread-safe enough for one process (a deque of
    timestamps under a short lock)."""
    import time

    now = time.monotonic()
    with _CLAIM_LOCK:
        if len(_CLAIM_BUCKET) > _CLAIM_MAX_BUCKETS:
            cutoff = now - 60
            for key in list(_CLAIM_BUCKET):
                bucket = _CLAIM_BUCKET[key]
                if not bucket or bucket[-1] < cutoff:
                    _CLAIM_BUCKET.pop(key, None)
        bucket = _CLAIM_BUCKET.setdefault(worker_id, [])
        while bucket and bucket[0] < now - 60:
            bucket.pop(0)
        if len(bucket) >= _CLAIM_PER_MINUTE:
            return False
        bucket.append(now)
        return True


class ClaimRequest(BaseModel):
    worker_id: str = ""
    poll_seconds: float = 0.0
    # The worker's current capability set; the queue routes on it.
    capabilities: list[str] = Field(default_factory=list)


@router.post("/jobs/claim")
async def claim_job(request: ClaimRequest, worker: Dict[str, Any] = Depends(_worker_from_header)):
    # Long-poll: a worker may wait, but the request must not hold a thread for
    # minutes. Poll in short slices so a disconnect is noticed quickly.
    import asyncio

    from fastapi import Response

    if not _claim_allowed(worker["worker_id"]):
        raise HTTPException(status_code=429, detail="claim rate limit exceeded for this worker")
    # Opportunistic retention: claim traffic is the natural clock for pruning.
    _queue.prune()
    budget = max(0.0, min(float(request.poll_seconds or 0.0), 25.0))
    deadline = asyncio.get_event_loop().time() + budget
    while True:
        # The lease is bound to the *token's* worker id. ``request.worker_id``
        # is the id the worker calls itself; it is display-only (``runtime_id``)
        # and can never authorize anything on another worker's behalf.
        job = _queue.claim(worker["worker_id"],
                           capabilities=request.capabilities or None,
                           runtime_id=request.worker_id)
        if job is not None:
            return {"job": _signed_job(job, worker, worker["_token"])}
        if asyncio.get_event_loop().time() >= deadline:
            # No work: an explicit 204, which the runner treats as "poll again".
            return Response(status_code=204)
        await asyncio.sleep(0.5)


class HeartbeatRequest(BaseModel):
    worker_id: str = ""


def _signed_job(job, worker_record: Dict[str, Any], token: str) -> Dict[str, Any]:
    """The job as the worker sees it, authenticated end to end.

    The signature covers argv, policy, env, identity, nonce and issue time with
    a per-worker key (derived from the token that authenticated this call), so
    a worker refuses a body that was altered in transit or by a compromised
    queue, and refuses to execute one twice.
    """
    from agent_sandbox.channel import JobEnvelope, sign_job

    # A job may sit in the queue for a long time before a worker claims it. The
    # worker rejects anything whose ``issued_at`` is too old (replay/freshness
    # guard), so the signature must be minted **at dispatch**, not at enqueue:
    # signing the enqueue time made every job older than the skew window
    # permanently unexecutable — it was claimed, refused, and silently dropped.
    import time
    import uuid

    job.nonce = uuid.uuid4().hex      # fresh nonce per dispatch (also anti-replay)
    job.issued_at = time.time()

    wire = job.to_worker()
    envelope = JobEnvelope(
        job_id=job.id, argv=job.argv, tenant_id=job.tenant_id,
        agent_type=job.agent_type, policy=job.policy, env=job.env,
        secret_env=job.secret_env, work_subdir=job.work_subdir,
        artifacts=getattr(job, "artifacts", []),
        requires=getattr(job, "requires", []),
        files=getattr(job, "files", {}),
        lease_seconds=job.lease_seconds,
        nonce=job.nonce, issued_at=job.issued_at,
    )
    wire["signature"] = sign_job(envelope, token)
    return wire


@router.post("/jobs/{job_id}/heartbeat")
async def heartbeat(job_id: str, request: HeartbeatRequest,
                    worker: Dict[str, Any] = Depends(_worker_from_header)):
    # Bound to the token, not to a body-supplied id: self-reporting another
    # worker's id must not extend (or cancel) a lease it does not own.
    directive = _queue.heartbeat(job_id, worker["worker_id"])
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
    # The per-task sandbox's lifecycle (cgroup on/off and why, released, …).
    # It travels inside the signed receipt, so it must be part of the payload
    # the control plane rebuilds to verify — a model that dropped it turned
    # every honest result from a sandbox-reporting worker into a 400.
    sandbox: Dict[str, Any] = Field(default_factory=dict)
    # Receipt: identity of the worker and the job it actually ran, plus the
    # signature that binds the payload to both.
    worker_id: str = ""
    tenant_id: str = ""
    nonce: str = ""
    cancelled: bool = False
    signature: str = ""


_MAX_RESULT_BYTES = 4_000_000


@router.post("/jobs/{job_id}/result")
async def report_result(job_id: str, request: ResultRequest,
                        worker: Dict[str, Any] = Depends(_worker_from_header)):
    payload = request.model_dump()
    if len(json.dumps(payload, ensure_ascii=False).encode("utf-8")) > _MAX_RESULT_BYTES:
        raise HTTPException(status_code=413, detail="result too large")
    job = _queue.get(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="unknown job")
    if job.state in {"done", "failed"}:
        raise HTTPException(status_code=409, detail="job already finished")
    # Authority to complete a job comes from the *signed receipt*, not from the
    # lease record. The signature is an HMAC over the whole result (job id,
    # tenant, the dispatch nonce, output) keyed with this worker's own token-
    # derived secret, so a worker that did not run this job cannot produce it.
    #
    # Checking the lease record instead was wrong in two ways:
    #   * It lost real work. Any lease reassignment — the sweeper requeueing a
    #     job whose heartbeat was briefly late, or a control-plane restart —
    #     made the worker that actually ran the job get a 403 and, after five
    #     retries, throw the genuine result away (measured in production:
    #     `heartbeat 200` then `result 403` on the same job).
    #   * A rogue token still could not pass verification, so the lease check
    #     added no security beyond what the signature already gives.
    # The signature is verified *before* anything is stored, and the result is
    # refused outright if it does not verify.
    #
    # The nonce pins the result to the dispatch the worker was handed, so a
    # worker that reuses an old job body cannot complete a re-dispatched job.
    receipt_note = _verify_receipt(job, payload, worker["_token"])
    if not receipt_note["verified"]:
        logger.warning(
            "result refused: job %s from worker record %s did not verify (%s)",
            job_id, worker["worker_id"], "; ".join(receipt_note["problems"]),
        )
        raise HTTPException(
            status_code=400,
            detail=f"result receipt did not verify: {'; '.join(receipt_note['problems'])}",
        )
    if job.worker_id != worker["worker_id"]:
        # Accepted, but note the drift: the lease record and the executor's
        # token disagree (requeue/restart). Worth a line so an operator can see
        # how often dispatch identity moves under a live job.
        logger.info(
            "result for job %s accepted from worker record %s; lease held by %s",
            job_id, worker["worker_id"], job.worker_id,
        )
    if not _queue.finish(job_id, payload, receipt=receipt_note):
        raise HTTPException(status_code=404, detail="unknown job")
    # A workspace row that mirrors this job should converge immediately rather
    # than wait for the next sweep tick; the sync pass is cheap and idempotent.
    _kick_workspace_sync()
    return {"ok": True, "receipt_verified": receipt_note["verified"]}



def _verify_receipt(job, payload: Dict[str, Any], token: str) -> Dict[str, Any]:
    from agent_sandbox.channel import ResultReceipt, verify_result

    receipt = ResultReceipt(
        job_id=job.id, worker_id=str(payload.get("worker_id") or ""),
        tenant_id=str(payload.get("tenant_id") or ""),
        nonce=str(payload.get("nonce") or ""),
        ok=bool(payload.get("ok")), returncode=int(payload.get("returncode") or 0),
        stdout=str(payload.get("stdout") or ""), stderr=str(payload.get("stderr") or ""),
        timed_out=bool(payload.get("timed_out")), cancelled=bool(payload.get("cancelled")),
        sandboxed=bool(payload.get("sandboxed", True)),
        error=payload.get("error"), artifacts=payload.get("artifacts") or {},
        # The worker signs the per-task sandbox's lifecycle along with the
        # output. Rebuilding the receipt without it made every result from a
        # worker that reports one fail verification.
        sandbox=payload.get("sandbox") or {},
    )
    problems: list[str] = []
    if receipt.nonce != job.nonce:
        problems.append("nonce mismatch")
    if receipt.tenant_id != job.tenant_id:
        problems.append("tenant mismatch")
    signature = str(payload.get("signature") or "")
    if not signature:
        problems.append("missing signature")
    else:
        try:
            verify_result(receipt, signature, token)
        except ValueError as exc:
            problems.append(str(exc))
    return {"verified": not problems, "problems": problems,
            "worker_id": receipt.worker_id, "nonce": receipt.nonce}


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
            # What this worker can take; the queue routes on the same set it
            # sends with each claim, so this is the operator's view of it.
            "capabilities": hello.get("capabilities") or [],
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
    # Identity of the work. Without an explicit tenant the job is attributed to
    # the submitting admin, so a job is never anonymous.
    tenant_id: str = ""
    agent_type: str = "shell"
    secret_env: list[str] = Field(default_factory=list, max_length=32)
    # Closed capability set the job needs; the queue only hands it to a worker
    # whose hello/claim advertised every requirement.
    requires: list[str] = Field(default_factory=list, max_length=8)


@router.post("/jobs")
async def submit_job(request: SubmitJobRequest,
                     admin: Dict[str, Any] = Depends(require_admin)):
    tenant = str(request.tenant_id or admin.get("user_id") or "")
    job = _queue.enqueue(
        argv=request.argv, policy=request.policy, env=request.env,
        work_subdir=request.work_subdir, artifacts=request.artifacts,
        lease_seconds=request.lease_seconds, tenant_id=tenant,
        agent_type=request.agent_type, secret_env=request.secret_env,
        requires=request.requires,
    )
    return {"job_id": job.id, "state": job.state}


@router.get("/jobs/{job_id}")
async def get_job(job_id: str, _admin: Dict[str, Any] = Depends(require_admin)):
    job = _queue.get(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="unknown job")
    return {"job_id": job.id, "state": job.state, "result": job.result,
            "worker_id": job.worker_id, "tenant_id": job.tenant_id,
            "agent_type": job.agent_type,
            # Did the worker's receipt verify? False means the payload is
            # stored but must not be trusted as that worker's genuine result.
            "receipt": job.receipt}


@router.post("/jobs/{job_id}/cancel")
async def cancel_job(job_id: str, _admin: Dict[str, Any] = Depends(require_admin)):
    outcome = _queue.cancel(job_id)
    if outcome is None:
        raise HTTPException(status_code=404, detail="unknown job")
    return {"ok": True, "outcome": outcome}


@router.delete("/jobs/{job_id}")
async def delete_job(job_id: str, _admin: Dict[str, Any] = Depends(require_admin)):
    """Drop a finished job (operator housekeeping; results are TTL-pruned too)."""
    job = _queue.get(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="unknown job")
    _queue.discard(job_id)
    return {"ok": True}


@router.get("/health")
async def queue_health():
    """Unauthenticated liveness for the worker's connectivity check."""
    return {"ok": True, "queue": _queue.stats()}
