"""Protocol security: what one valid worker token must NOT be able to do.

Assumption: the worker executes untrusted code, so a *single* compromised
worker (or a process that stole one token) is realistic. The protocol must
confine it to its own jobs. The attacks below were all reproducible against the
pre-fix control plane; each test pins the fix.
"""
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.backend import sandbox_control as sc
from app.backend import sandbox_routes as sr


def _client():
    app = FastAPI()
    app.include_router(sr.router)
    return TestClient(app)


def _fresh():
    sr._queue = sc.SandboxJobQueue()
    sr._tokens = sc.RunnerTokenStore()
    sr._worker_hello.clear()


def _issue(client, label):
    token = sr._tokens.issue(label)
    return token, {"Authorization": f"Bearer {token}"}


def _claim(client, auth, worker_id="", capabilities=None):
    body = {"worker_id": worker_id, "poll_seconds": 0,
            "capabilities": capabilities or ["sandbox", "files", "artifacts", "reset"]}
    return client.post("/api/v1/sandbox/jobs/claim", json=body, headers=auth)


@pytest.mark.unit
def test_a_worker_cannot_report_another_workers_job():
    """A rogue worker must not be able to complete someone else's job.

    Before the fix, any valid token could POST a result for any leased job:
    the job was marked done, the forged stdout was stored (flagged unverified),
    and the real worker's genuine result was then rejected with 404 — the
    work was lost and the user saw attacker-chosen output.
    """
    _fresh()
    client = _client()
    _, victim_auth = _issue(client, "victim")
    _, rogue_auth = _issue(client, "rogue")

    victim_job = sr._queue.enqueue(argv=["python3", "main.py"], tenant_id="alice")
    victim_claim = _claim(client, victim_auth, capabilities=["sandbox"]).json()["job"]
    assert victim_claim["id"] == victim_job.id

    forged = client.post(f"/api/v1/sandbox/jobs/{victim_job.id}/result", json={
        "job_id": victim_job.id, "ok": True, "returncode": 0,
        # no signature, attacker-chosen output
        "stdout": "FORGED", "worker_id": "victim",
    }, headers=rogue_auth)
    assert forged.status_code in {403, 409}, forged.text

    job = sr._queue.get(victim_job.id)
    assert job.state == "leased", "a rogue report must not complete the job"
    assert not (job.result or {}).get("stdout"), "forged output must not be stored"


@pytest.mark.unit
def test_heartbeat_is_bound_to_the_owning_token():
    """Self-reporting another worker's id must not let a rogue extend its lease."""
    _fresh()
    client = _client()
    _, victim_auth = _issue(client, "victim")
    _, rogue_auth = _issue(client, "rogue")
    job = sr._queue.enqueue(argv=["/bin/true"])
    _claim(client, victim_auth, capabilities=["sandbox"])
    beat = client.post(f"/api/v1/sandbox/jobs/{job.id}/heartbeat",
                       json={"worker_id": "victim"}, headers=rogue_auth)
    assert beat.status_code == 404, beat.text


@pytest.mark.unit
def test_claim_identity_comes_from_the_token_not_the_request_body():
    """The queue must attribute a job to the authenticated token, never to an
    id the caller typed. Otherwise a rogue worker can impersonate another's
    identity in the queue and in the operator's view."""
    _fresh()
    client = _client()
    token, auth = _issue(client, "w")
    record = sr._tokens.validate(token)
    victim_id = "some-other-machine"
    job = sr._queue.enqueue(argv=["/bin/true"])
    r = _claim(client, auth, worker_id=victim_id)
    assert r.status_code == 200
    claimed = sr._queue.get(job.id)
    assert claimed.worker_id == record["worker_id"]
    # The self-reported id is display-only, never the authority.
    assert getattr(claimed, "worker_runtime_id", "") == victim_id


@pytest.mark.unit
def test_unverified_receipt_does_not_complete_a_job():
    """A result whose signature does not verify is refused, not stored as done."""
    _fresh()
    client = _client()
    token, auth = _issue(client, "w")
    job = sr._queue.enqueue(argv=["/bin/true"])
    _claim(client, auth, capabilities=["sandbox"])
    r = client.post(f"/api/v1/sandbox/jobs/{job.id}/result", json={
        "job_id": job.id, "ok": True, "returncode": 0, "stdout": "x",
        "worker_id": "w", "signature": "not-a-real-signature",
    }, headers=auth)
    assert r.status_code in {400, 403, 409}, r.text
    assert sr._queue.get(job.id).state == "leased"


@pytest.mark.unit
def test_oversized_result_is_refused_before_storage():
    _fresh()
    client = _client()
    _, auth = _issue(client, "w")
    job = sr._queue.enqueue(argv=["/bin/true"])
    _claim(client, auth, capabilities=["sandbox"])
    r = client.post(f"/api/v1/sandbox/jobs/{job.id}/result", json={
        "job_id": job.id, "ok": True, "returncode": 0,
        "stdout": "A" * (5 * 1024 * 1024), "worker_id": "w", "nonce": "x",
    }, headers=auth)
    assert r.status_code == 413
