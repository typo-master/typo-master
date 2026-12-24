"""Protocol security: what one valid worker token must NOT be able to do.

Assumption: the worker executes untrusted code, so a *single* compromised
worker (or a process that stole one token) is realistic. The protocol must
confine it to its own jobs. The attacks below were all reproducible against the
pre-fix control plane; each test pins the fix.

Note on imports: ``tests/conftest.py`` clears ``app.backend.*`` from
``sys.modules`` before every test (to give each test a fresh app). So each test
instantiates the route module itself instead of holding a module-level
reference that could become a stale copy.
"""
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient


def _app():
    """A fresh app + route module state for one test."""
    import app.backend.sandbox_control as sc
    import app.backend.sandbox_routes as sr

    sr._queue = sc.SandboxJobQueue()
    sr._tokens = sc.RunnerTokenStore()
    sr._bootstrap.clear()
    sr._worker_hello.clear()
    sr._CLAIM_BUCKET.clear()
    app = FastAPI()
    app.include_router(sr.router)
    return sr, TestClient(app)


def _issue(sr, label):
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
    sr, client = _app()
    _, victim_auth = _issue(sr, "victim")
    _, rogue_auth = _issue(sr, "rogue")

    victim_job = sr._queue.enqueue(argv=["python3", "main.py"], tenant_id="alice")
    claimed = _claim(client, victim_auth, capabilities=["sandbox"]).json()["job"]
    assert claimed["id"] == victim_job.id

    forged = client.post(f"/api/v1/sandbox/jobs/{victim_job.id}/result", json={
        "job_id": victim_job.id, "ok": True, "returncode": 0,
        "stdout": "FORGED", "worker_id": "victim",   # no signature
    }, headers=rogue_auth)
    # A forged result is refused because its *receipt* does not verify (400),
    # not because of the lease record: the signature is the authority, so a
    # token that cannot sign for this job can never complete it.
    assert forged.status_code in {400, 403, 409}, forged.text
    job = sr._queue.get(victim_job.id)
    assert job.state == "leased", "a rogue report must not complete the job"
    assert not (job.result or {}).get("stdout")


@pytest.mark.unit
def test_heartbeat_is_bound_to_the_owning_token():
    """Self-reporting another worker's id must not extend its lease."""
    sr, client = _app()
    _, victim_auth = _issue(sr, "victim")
    _, rogue_auth = _issue(sr, "rogue")
    job = sr._queue.enqueue(argv=["/bin/true"])
    _claim(client, victim_auth, capabilities=["sandbox"])
    beat = client.post(f"/api/v1/sandbox/jobs/{job.id}/heartbeat",
                       json={"worker_id": "victim"}, headers=rogue_auth)
    assert beat.status_code == 404, beat.text


@pytest.mark.unit
def test_claim_identity_comes_from_the_token_not_the_request_body():
    """A job is attributed to the authenticated token, never an id the caller
    typed — otherwise a rogue worker impersonates another machine."""
    sr, client = _app()
    token, auth = _issue(sr, "w")
    record = sr._tokens.validate(token)
    job = sr._queue.enqueue(argv=["/bin/true"])
    assert _claim(client, auth, worker_id="some-other-machine").status_code == 200
    claimed = sr._queue.get(job.id)
    assert claimed.worker_id == record["worker_id"]
    assert getattr(claimed, "worker_runtime_id", "") == "some-other-machine"


@pytest.mark.unit
def test_unverified_receipt_does_not_complete_a_job():
    """A result that does not verify is refused, not stored as done."""
    sr, client = _app()
    token, auth = _issue(sr, "w")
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
    sr, client = _app()
    _, auth = _issue(sr, "w")
    job = sr._queue.enqueue(argv=["/bin/true"])
    _claim(client, auth, capabilities=["sandbox"])
    r = client.post(f"/api/v1/sandbox/jobs/{job.id}/result", json={
        "job_id": job.id, "ok": True, "returncode": 0,
        "stdout": "A" * (5 * 1024 * 1024), "worker_id": "w", "nonce": "x",
    }, headers=auth)
    assert r.status_code == 413


@pytest.mark.unit
def test_a_stolen_token_cannot_flood_claim():
    """Claims are metered per worker so a stolen token cannot spin the queue."""
    sr, client = _app()
    original = sr._CLAIM_PER_MINUTE
    try:
        sr._CLAIM_PER_MINUTE = 5
        sr._CLAIM_BUCKET.clear()
        assert [sr._claim_allowed("worker-x") for _ in range(8)] == [True] * 5 + [False] * 3
        assert sr._claim_allowed("worker-y") is True
        sr._CLAIM_BUCKET.clear()
        _, auth = _issue(sr, "flooder")
        codes = [_claim(client, auth, capabilities=["sandbox"]).status_code
                 for _ in range(7)]
        assert codes[:5] == [204] * 5, codes
        assert codes[5:] == [429] * 2, codes
    finally:
        sr._CLAIM_PER_MINUTE = original
        sr._CLAIM_BUCKET.clear()


@pytest.mark.unit
def test_a_genuine_result_survives_a_lease_reassignment():
    """Measured in production: the sweeper requeued a job whose heartbeat was a
    moment late, and the worker that had actually run it then got `403` on its
    report, retried five times, and threw the genuine result away
    (`heartbeat 200` followed by `result 403` on the same job). The signed
    receipt is the authority to complete a job, so a requeue must not discard
    the real output."""
    from agent_sandbox.channel import ResultReceipt, sign_result

    sr, client = _app()
    token, auth = _issue(sr, "real-worker")
    job = sr._queue.enqueue(argv=["/bin/true"], tenant_id="alice")
    _claim(client, auth, capabilities=["sandbox"])
    assert job.worker_id == sr._tokens.validate(token)["worker_id"]

    # The sweeper requeues the lease (a late heartbeat): the job is now queued
    # with no lease holder, but the real worker still holds its signed body.
    with sr._queue._lock:
        job.state, job.worker_id = "queued", None
        if job.id not in sr._queue._queue:
            sr._queue._queue.append(job.id)

    receipt = ResultReceipt(job_id=job.id, worker_id="real-worker",
                            tenant_id=job.tenant_id, nonce=job.nonce, ok=True,
                            returncode=0, stdout="REAL", stderr="")
    posted = client.post(f"/api/v1/sandbox/jobs/{job.id}/result", json={
        "job_id": job.id, "worker_id": "real-worker", "tenant_id": job.tenant_id,
        "nonce": job.nonce, "ok": True, "returncode": 0, "stdout": "REAL",
        "signature": sign_result(receipt, token),
    }, headers=auth)
    assert posted.status_code == 200, posted.text
    stored = sr._queue.get(job.id)
    assert stored.state == "done"
    assert stored.result["stdout"] == "REAL"
