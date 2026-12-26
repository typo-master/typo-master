"""Sandbox control-plane: hand confined jobs to remote runners.

The execution layer is the standalone ``agent-sandbox`` package: a worker on any
machine (a VPS abroad, a spare box) polls **out** to this API, runs the job inside
bubblewrap there, and reports back. This module is only the control plane half:

* it owns the queue (MySQL, so a restart does not lose work),
* it issues per-worker bearer tokens and revokes them narrowly,
* it never executes anything itself — that is the point of the split.

Protocol matches ``agent_sandbox.runner`` exactly; see that repo's docs/RUNNER.md.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import secrets
import threading
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from src.agent_framework.logger import get_logger

logger = get_logger(__name__)


# The closed capability set, mirrored from ``agent_sandbox.capabilities`` as
# data (not imported): a worker cannot widen routing by exporting a new name,
# and a job cannot ask for something the protocol does not define. Keep the two
# lists identical; the workspace flow depends on sandbox/files/artifacts/reset,
# and ``cgroup-limits`` is what lets it require a per-job kernel resource box.
KNOWN_CAPABILITIES = frozenset({"sandbox", "files", "artifacts", "reset",
                                "network", "net-isolated", "cgroup-limits"})


def satisfies(advertised, requires) -> bool:
    """Whether a worker's capabilities cover a job's requirements.

    Both directions are closed-set: an undefined *requirement* never matches
    (the job waits), and an undefined *advertised* capability is ignored (a
    worker cannot claim a job by inventing a label).
    """
    need = {str(r) for r in (requires or [])}
    if not need:
        return True
    if not need <= KNOWN_CAPABILITIES:
        return False
    have = {str(c) for c in (advertised or []) if str(c) in KNOWN_CAPABILITIES}
    return need <= have


# How long a claimed job stays leased before another worker may take it.
DEFAULT_LEASE_SECONDS = 60.0
# How long a finished job's result is kept for the caller to pick up.
RESULT_TTL_SECONDS = 3600.0


def _now() -> float:
    return time.time()


def token_fingerprint(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()[:16]


@dataclass
class SandboxJob:
    id: str
    argv: List[str]
    policy: Dict[str, Any] = field(default_factory=dict)
    env: Dict[str, str] = field(default_factory=dict)
    work_subdir: str = ""
    artifacts: List[str] = field(default_factory=list)
    # Input files: {"relative/path": base64}. Materialised inside the job's
    # work dir by the runner; the workspace flow uses this to ship a user's
    # project to a worker with no shared filesystem.
    files: Dict[str, str] = field(default_factory=dict)
    # Identity of the work: whose tenant/user it is, which agent runtime it
    # runs, and which env vars carry credentials (redacted before upload).
    tenant_id: str = ""
    agent_type: str = "shell"
    secret_env: List[str] = field(default_factory=list)
    nonce: str = ""
    issued_at: float = 0.0
    # Closed capability set this job needs (e.g. ["network"]). A worker that
    # does not advertise every requirement never receives the job.
    requires: List[str] = field(default_factory=list)
    lease_seconds: float = DEFAULT_LEASE_SECONDS
    state: str = "queued"          # queued | leased | done | failed
    # Receipt the worker sent back (worker_id, tenant, nonce, signature).
    receipt: Optional[Dict[str, Any]] = None
    # ``worker_id`` is the token's identity — the authority. A worker may
    # self-report a stable machine id ("runtime id"), and it is kept here for
    # display and audit only: it never authorizes anything.
    worker_id: Optional[str] = None
    worker_runtime_id: str = ""
    leased_at: float = 0.0
    created_at: float = field(default_factory=_now)
    result: Optional[Dict[str, Any]] = None
    # Set by an operator; the worker sees it on the next heartbeat and stops.
    cancel_requested: bool = False

    def to_worker(self) -> Dict[str, Any]:
        return {
            "id": self.id,
            "argv": self.argv,
            "policy": self.policy,
            "env": self.env,
            "work_subdir": self.work_subdir,
            "artifacts": self.artifacts,
            "files": self.files,
            "lease_seconds": self.lease_seconds,
            "tenant_id": self.tenant_id,
            "agent_type": self.agent_type,
            "secret_env": self.secret_env,
            "requires": self.requires,
            "nonce": self.nonce,
            "issued_at": self.issued_at,
        }


class SandboxJobQueue:
    """In-process queue with pluggable persistence.

    Job bodies are small (an argv vector). Results are capped by the
    runner before they arrive. Keeping this in memory is fine for a single API
    process; ``persist`` lets a deployment write the queue to disk so a restart
    resumes rather than silently dropping jobs.
    """

    def __init__(self, persist_path: Optional[str] = None) -> None:
        self._lock = threading.Lock()
        self._jobs: Dict[str, SandboxJob] = {}
        self._queue: List[str] = []
        self._persist_path = persist_path
        if persist_path:
            self._load()

    # -- persistence (optional) ------------------------------------------- #
    def _load(self) -> None:
        try:
            with open(self._persist_path, "r", encoding="utf-8") as handle:
                data = json.load(handle)
        except (OSError, ValueError):
            return
        for raw in data.get("jobs", []):
            job = SandboxJob(**raw)
            self._jobs[job.id] = job
            if job.state == "queued":
                self._queue.append(job.id)

    def _save(self) -> None:
        if not self._persist_path:
            return
        payload = {"jobs": [job.__dict__ for job in self._jobs.values()]}
        try:
            os.makedirs(os.path.dirname(self._persist_path), exist_ok=True)
            tmp = f"{self._persist_path}.tmp"
            with open(tmp, "w", encoding="utf-8") as handle:
                json.dump(payload, handle)
            os.replace(tmp, self._persist_path)
        except OSError as exc:  # pragma: no cover - disk issue
            logger.warning("could not persist sandbox queue: %s", exc)

    # -- operations -------------------------------------------------------- #
    def enqueue(self, *, argv: List[str], policy: Optional[Dict[str, Any]] = None,
                env: Optional[Dict[str, str]] = None, work_subdir: str = "",
                artifacts: Optional[List[str]] = None,
                files: Optional[Dict[str, str]] = None,
                lease_seconds: float = DEFAULT_LEASE_SECONDS,
                tenant_id: str = "", agent_type: str = "shell",
                secret_env: Optional[List[str]] = None,
                requires: Optional[List[str]] = None) -> SandboxJob:
        job = SandboxJob(
            id=str(uuid.uuid4()),
            argv=[str(part) for part in argv],
            policy=dict(policy or {}),
            env={str(k): str(v) for k, v in (env or {}).items()},
            work_subdir=str(work_subdir or ""),
            artifacts=[str(g) for g in (artifacts or [])][:32],
            files={str(k): str(v) for k, v in (files or {}).items()},
            lease_seconds=float(lease_seconds),
            tenant_id=str(tenant_id or ""),
            agent_type=str(agent_type or "shell"),
            secret_env=[str(n) for n in (secret_env or [])],
            requires=[str(r) for r in (requires or [])],
            nonce=secrets.token_hex(16),
            issued_at=_now(),
        )
        with self._lock:
            self._jobs[job.id] = job
            self._queue.append(job.id)
            self._save()
        return job

    def claim(self, worker_id: str, capabilities: Optional[List[str]] = None,
              runtime_id: str = "") -> Optional[SandboxJob]:
        """Take the oldest available job this worker is able to run, or None.

        A leased job that stopped heartbeating ("stale") becomes claimable again:
        its entry stays in the queue rather than being removed on claim, so a
        worker that dies mid-job does not lose the work.

        ``capabilities`` is the worker's current advertised set (from its claim
        request). A job that declares ``requires`` is skipped — left queued for
        a worker that has them — never handed over and refused after the fact.
        """
        have = set(capabilities or [])
        with self._lock:
            now = _now()
            for job_id in list(self._queue):
                job = self._jobs.get(job_id)
                if job is None or job.state in {"done", "failed"}:
                    self._queue.remove(job_id)
                    continue
                if not satisfies(have, job.requires):
                    continue
                stale = job.state == "leased" and now - job.leased_at > job.lease_seconds * 2
                if job.state == "queued" or stale:
                    job.state, job.worker_id, job.leased_at = "leased", worker_id, now
                    # Display-only: what the worker calls itself. The lease is
                    # bound to ``worker_id`` (the token), so a body field cannot
                    # impersonate another worker's lease.
                    job.worker_runtime_id = str(runtime_id or "")
                    self._save()
                    return job
        return None

    def heartbeat(self, job_id: str, worker_id: str) -> Optional[str]:
        """Refresh the lease and return a directive for the worker.

        ``"cancel"`` when an operator asked to stop; ``""`` otherwise; ``None``
        when the lease is no longer held by this worker.
        """
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None or job.worker_id != worker_id:
                return None
            job.leased_at = _now()
            return "cancel" if job.cancel_requested else ""

    def cancel(self, job_id: str) -> Optional[str]:
        """Ask the worker to stop. Queued jobs are dropped outright."""
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None:
                return None
            if job.state == "queued":
                job.state = "failed"
                job.result = {"job_id": job_id, "ok": False, "returncode": -1,
                              "stdout": "", "stderr": "", "error": "cancelled before start"}
                if job_id in self._queue:
                    self._queue.remove(job_id)
                self._save()
                return "dropped"
            if job.state == "leased":
                job.cancel_requested = True
                self._save()
                return "signalled"
            return "already finished"

    def finish(self, job_id: str, payload: Dict[str, Any],
               receipt: Optional[Dict[str, Any]] = None) -> bool:
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None:
                return False
            job.state = "done"
            job.result = payload
            job.receipt = receipt
            job.leased_at = _now()
            # Remove from the queue once terminal so it is not re-claimed.
            if job_id in self._queue:
                self._queue.remove(job_id)
            self._save()
        return True

    def discard(self, job_id: str) -> bool:
        with self._lock:
            job = self._jobs.pop(job_id, None)
            if job is None:
                return False
            if job_id in self._queue:
                self._queue.remove(job_id)
            self._save()
            return True

    def get(self, job_id: str) -> Optional[SandboxJob]:
        with self._lock:
            return self._jobs.get(job_id)

    def prune(self, keep_seconds: float = RESULT_TTL_SECONDS) -> int:
        """Drop terminal jobs whose result has been waiting too long.

        Without this the queue file grows forever: every finished job and its
        stdout/stderr stay in memory and on disk. Results are meant to be read
        soon after completion; keeping a TTL bounds both.
        """
        cutoff = _now() - keep_seconds
        removed = 0
        with self._lock:
            for job_id, job in list(self._jobs.items()):
                if job.state not in {"done", "failed"}:
                    continue
                finished_at = job.leased_at or job.created_at
                if finished_at < cutoff:
                    self._jobs.pop(job_id, None)
                    if job_id in self._queue:
                        self._queue.remove(job_id)
                    removed += 1
            if removed:
                self._save()
        return removed

    def stats(self) -> Dict[str, int]:
        with self._lock:
            counts = {"queued": 0, "leased": 0, "done": 0, "failed": 0}
            for job in self._jobs.values():
                counts[job.state] = counts.get(job.state, 0) + 1
            return counts

    def tenant_active_count(self, tenant_id: str) -> int:
        """Jobs from this tenant that are still queued or leased.

        The workspace API uses it as a per-user concurrency gate: with no
        global limiter, one account submitting many workspaces could otherwise
        occupy every worker slot at once.
        """
        if not tenant_id:
            return 0
        with self._lock:
            return sum(
                1 for job in self._jobs.values()
                if job.tenant_id == tenant_id and job.state in {"queued", "leased"}
            )

    def sweep(self) -> int:
        """Requeue leased jobs whose worker stopped heartbeating.

        ``claim()`` already treats a stale lease as claimable, but that only
        runs when a worker asks for work — a single dead worker means nobody
        ever calls claim and the job waits forever. A background sweeper makes
        recovery independent of traffic.
        """
        requeued = 0
        now = _now()
        with self._lock:
            for job in self._jobs.values():
                if job.state != "leased":
                    continue
                if now - job.leased_at > job.lease_seconds * 2:
                    job.state, job.worker_id = "queued", None
                    if job.id not in self._queue:
                        self._queue.append(job.id)
                    requeued += 1
            if requeued:
                self._save()
        return requeued

    def wait_for(self, job_id: str, timeout: float) -> Optional[SandboxJob]:
        deadline = _now() + timeout
        while _now() < deadline:
            job = self.get(job_id)
            if job is not None and job.state in {"done", "failed"}:
                return job
            time.sleep(0.2)
        return self.get(job_id)


class RunnerTokenStore:
    """Per-worker bearer tokens.

    Stored as SHA-256 fingerprints only — never the token itself — so a database
    or log leak does not hand out working credentials. Revoking one worker does
    not affect the others.
    """

    def __init__(self, persist_path: Optional[str] = None) -> None:
        self._lock = threading.Lock()
        self._workers: Dict[str, Dict[str, Any]] = {}
        self._persist_path = persist_path
        if persist_path:
            self._load()

    # Only fingerprints and metadata are written; the token itself never is.
    def _load(self) -> None:
        try:
            with open(self._persist_path, "r", encoding="utf-8") as handle:
                data = json.load(handle)
        except (OSError, ValueError):
            return
        self._workers = {rec["worker_id"]: rec for rec in data.get("workers", [])
                         if isinstance(rec, dict) and rec.get("worker_id")}

    def _save(self) -> None:
        if not self._persist_path:
            return
        try:
            os.makedirs(os.path.dirname(self._persist_path), exist_ok=True)
            tmp = f"{self._persist_path}.tmp"
            with open(tmp, "w", encoding="utf-8") as handle:
                json.dump({"workers": list(self._workers.values())}, handle)
            os.replace(tmp, self._persist_path)
        except OSError as exc:  # pragma: no cover - disk issue
            logger.warning("could not persist runner tokens: %s", exc)

    def bind_runtime_id(self, worker_id: str, runtime_id: str) -> bool:
        """Learn the id the runner reports.

        The token's ``worker_id`` is a random handle minted at enrolment; the
        runner reports a stable machine-derived one. Heartbeats are addressed by
        the runtime id, so the control plane stores it alongside the token.
        """
        with self._lock:
            record = self._workers.get(worker_id)
            if record is None:
                return False
            record["runtime_id"] = runtime_id
            self._save()
            return True

    def by_runtime_id(self, runtime_id: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            for record in self._workers.values():
                if record.get("runtime_id") == runtime_id:
                    return record
        return None

    def issue(self, label: str) -> str:
        token = f"asbx_{secrets.token_urlsafe(32)}"
        record = {
            "worker_id": str(uuid.uuid4()),
            "label": label,
            "fingerprint": token_fingerprint(token),
            "issued_at": datetime.now(timezone.utc).isoformat(),
            "revoked": False,
        }
        with self._lock:
            self._workers[record["worker_id"]] = record
            self._save()
        return token

    def validate(self, token: str) -> Optional[Dict[str, Any]]:
        if not token:
            return None
        fingerprint = token_fingerprint(token)
        with self._lock:
            candidates = list(self._workers.values())
        for record in candidates:
            if record["revoked"]:
                continue
            if hmac.compare_digest(record["fingerprint"], fingerprint):
                return record
        return None

    def revoke(self, worker_id: str) -> bool:
        with self._lock:
            record = self._workers.get(worker_id)
            if record is None:
                return False
            record["revoked"] = True
            self._save()
            return True

    def list_workers(self) -> List[Dict[str, Any]]:
        with self._lock:
            return [
                {k: v for k, v in record.items() if k != "fingerprint"}
                for record in self._workers.values()
            ]
