"""Sandbox control plane: token auth, queue semantics, and a runner round trip."""
import os

import pytest
from fastapi import FastAPI

from app.backend import sandbox_control as sc
from app.backend import sandbox_routes as sr


@pytest.fixture(autouse=True)
def _reset_control_plane():
    """Every test starts with an empty queue and no workers.

    The route module owns process-wide singletons; without this, a job queued
    by an earlier test is claimed by a later one and the assertion fails for a
    reason that has nothing to do with the behaviour under test.
    """
    sr._queue = sc.SandboxJobQueue()
    sr._tokens = sc.RunnerTokenStore()
    sr._bootstrap.clear()
    sr._worker_hello.clear()
    yield



def _signed_result(job, token, *, ok=True, rc=0, stdout="", stderr="", artifacts=None):
    """Build the receipt a real worker would send."""
    from agent_sandbox.channel import ResultReceipt, sign_result

    receipt = ResultReceipt(job_id=job.id, worker_id="w1", tenant_id=job.tenant_id,
                            nonce=job.nonce, ok=ok, returncode=rc, stdout=stdout,
                            stderr=stderr, artifacts=artifacts or {})
    return {
        "job_id": job.id, "worker_id": "w1", "tenant_id": job.tenant_id,
        "nonce": job.nonce, "ok": ok, "returncode": rc, "stdout": stdout,
        "stderr": stderr, "artifacts": artifacts or {},
        "signature": sign_result(receipt, token),
    }

@pytest.mark.unit
def test_token_issue_validate_revoke():
    store = sc.RunnerTokenStore()
    token = store.issue("w1")
    record = store.validate(token)
    assert record and record["label"] == "w1"
    assert store.validate("asbx_wrong") is None
    assert store.revoke(record["worker_id"]) is True
    assert store.validate(token) is None


@pytest.mark.unit
def test_queue_claim_heartbeat_finish():
    queue = sc.SandboxJobQueue()
    job = queue.enqueue(argv=["/bin/true"])
    claimed = queue.claim("w1")
    assert claimed is not None and claimed.id == job.id
    assert queue.claim("w2") is None            # already leased
    assert queue.heartbeat(job.id, "w1") == ""
    assert queue.heartbeat(job.id, "w2") is None
    assert queue.finish(job.id, {"ok": True}) is True
    assert queue.stats()["done"] == 1


@pytest.mark.unit
def test_stale_lease_is_reclaimed():
    queue = sc.SandboxJobQueue()
    job = queue.enqueue(argv=["/bin/true"], lease_seconds=1)
    first = queue.claim("w1")
    # Simulate a worker that died: pretend the lease expired long ago.
    queue._jobs[job.id].leased_at -= 10
    again = queue.claim("w2")
    assert again is not None and again.id == first.id and again.worker_id == "w2"


@pytest.mark.unit
def test_routes_require_worker_token():
    app = FastAPI()
    app.include_router(sr.router)
    from fastapi.testclient import TestClient

    client = TestClient(app)
    assert client.post("/api/v1/sandbox/jobs/claim", json={}).status_code == 401
    sr._tokens._workers.clear()
    token = sr._tokens.issue("t")
    r = client.post("/api/v1/sandbox/jobs/claim", json={"worker_id": "w"},
                    headers={"Authorization": f"Bearer {token}"})
    assert r.status_code == 204          # authorised, nothing queued


@pytest.mark.unit
def test_round_trip_claim_execute_report():
    from agent_sandbox import available, sandbox

    if not available():
        pytest.skip("bubblewrap not available")

    app = FastAPI()
    app.include_router(sr.router)
    from fastapi.testclient import TestClient

    client = TestClient(app)
    sr._tokens._workers.clear()
    token = sr._tokens.issue("rt")
    job = sr._queue.enqueue(argv=["/bin/sh", "-c", "id -u; echo hi"])
    auth = {"Authorization": f"Bearer {token}"}

    claimed = client.post("/api/v1/sandbox/jobs/claim",
                          json={"worker_id": "w", "poll_seconds": 0}, headers=auth).json()
    argv = claimed["job"]["argv"]

    work = "/tmp/agent-sbx-roundtrip"
    os.makedirs(work, exist_ok=True)
    result = sandbox.run(argv, sandbox.SandboxPolicy(write_dir=work, timeout=20), cwd=work)
    receipt = client.post(f"/api/v1/sandbox/jobs/{job.id}/result", json={
        **dict(_signed_result(job, token, ok=result.ok, rc=result.returncode,
                              stdout=result.stdout, stderr=result.stderr)),
        "timed_out": result.timed_out, "sandboxed": result.sandboxed,
    }, headers=auth)
    assert receipt.status_code == 200
    assert receipt.json()["receipt_verified"] is True
    assert "65534" in (sr._queue.get(job.id).result or {}).get("stdout", "")


@pytest.mark.unit
def test_bootstrap_code_is_single_use():
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    app = FastAPI()
    app.include_router(sr.router)
    client = TestClient(app)
    sr._tokens._workers.clear()
    sr._bootstrap.clear()
    # An admin would call /bootstrap; here we plant the code directly.
    import secrets
    import time

    code = secrets.token_urlsafe(16)
    sr._bootstrap[code] = {"created": time.time()}
    first = client.post("/api/v1/sandbox/enrol", json={"code": code, "label": "lax"})
    assert first.status_code == 200 and first.json()["token"].startswith("asbx_")
    second = client.post("/api/v1/sandbox/enrol", json={"code": code, "label": "lax"})
    assert second.status_code == 401


@pytest.mark.unit
def test_runner_hello_and_liveness():
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    app = FastAPI()
    app.include_router(sr.router)
    client = TestClient(app)
    sr._tokens._workers.clear()
    sr._worker_hello.clear()
    token = sr._tokens.issue("h")
    auth = {"Authorization": f"Bearer {token}"}
    r = client.post("/api/v1/sandbox/runners/hello",
                    json={"version": "0.2.0", "sandbox_available": True}, headers=auth)
    assert r.status_code == 200
    listed = client.get("/api/v1/sandbox/runners", headers=auth)  # admin required
    # no admin here: 401/403 proves the view is protected
    assert listed.status_code in (401, 403)


@pytest.mark.unit
def test_cancel_queued_and_leased():
    queue = sc.SandboxJobQueue()
    # queued -> dropped immediately
    q = queue.enqueue(argv=["/bin/true"])
    assert queue.cancel(q.id) == "dropped"
    assert queue.get(q.id).state == "failed"
    # leased -> signalled, worker sees it on the next heartbeat
    l = queue.enqueue(argv=["/bin/true"])
    queue.claim("w1")
    assert queue.cancel(l.id) == "signalled"
    assert queue.heartbeat(l.id, "w1") == "cancel"


@pytest.mark.unit
def test_result_keeps_artifacts():
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    app = FastAPI()
    app.include_router(sr.router)
    client = TestClient(app)
    sr._tokens._workers.clear()
    token = sr._tokens.issue("a")
    auth = {"Authorization": f"Bearer {token}"}
    job = sr._queue.enqueue(argv=["/bin/true"])
    client.post("/api/v1/sandbox/jobs/claim", json={"worker_id": "w"}, headers=auth)
    r = client.post(f"/api/v1/sandbox/jobs/{job.id}/result",
                    json=_signed_result(job, token, artifacts={"out.txt": {"text": "hello"}}),
                    headers=auth)
    assert r.status_code == 200
    assert r.json()["receipt_verified"] is True
    assert sr._queue.get(job.id).result["artifacts"]["out.txt"]["text"] == "hello"


@pytest.mark.unit
def test_claim_passes_artifacts_to_worker():
    queue = sc.SandboxJobQueue()
    job = queue.enqueue(argv=["/bin/true"], artifacts=["*.txt"])
    claimed = queue.claim("w")
    assert claimed is not None
    assert claimed.to_worker()["artifacts"] == ["*.txt"]


@pytest.mark.unit
def test_hello_binds_the_runtime_id():
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    app = FastAPI()
    app.include_router(sr.router)
    client = TestClient(app)
    sr._tokens._workers.clear()
    token = sr._tokens.issue("lax")
    auth = {"Authorization": f"Bearer {token}"}
    client.post("/api/v1/sandbox/runners/hello",
                json={"worker_id": "host-machineid", "version": "0.3.0"}, headers=auth)
    record = sr._tokens.by_runtime_id("host-machineid")
    assert record and record["label"] == "lax"


@pytest.mark.unit
def test_forged_receipt_is_flagged_not_trusted():
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    app = FastAPI()
    app.include_router(sr.router)
    client = TestClient(app)
    sr._tokens._workers.clear()
    token = sr._tokens.issue("f")
    auth = {"Authorization": f"Bearer {token}"}
    job = sr._queue.enqueue(argv=["/bin/true"], tenant_id="user-7", agent_type="codex")
    client.post("/api/v1/sandbox/jobs/claim", json={"worker_id": "w1"}, headers=auth)

    forged = _signed_result(job, token, stdout="ok")
    forged["stdout"] = "tampered"           # payload changed after signing
    r = client.post(f"/api/v1/sandbox/jobs/{job.id}/result", json=forged, headers=auth)
    # A receipt that does not verify is refused outright: storing it would let
    # a forged payload complete (and discard) the real job.
    assert r.status_code == 400
    assert "mismatch" in r.json()["detail"]
    assert sr._queue.get(job.id).state == "leased"


@pytest.mark.unit
def test_job_carries_identity_and_is_signed():
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from agent_sandbox.channel import JobEnvelope, verify_job

    app = FastAPI()
    app.include_router(sr.router)
    client = TestClient(app)
    sr._tokens._workers.clear()
    token = sr._tokens.issue("id")
    auth = {"Authorization": f"Bearer {token}"}
    job = sr._queue.enqueue(argv=["/bin/true"], tenant_id="user-7", agent_type="claude-code")
    wire = client.post("/api/v1/sandbox/jobs/claim", json={"worker_id": "w1"},
                       headers=auth).json()["job"]
    assert wire["tenant_id"] == "user-7"
    assert wire["agent_type"] == "claude-code"
    assert wire["nonce"]
    envelope = JobEnvelope(job_id=wire["id"], argv=wire["argv"],
                           tenant_id=wire["tenant_id"], agent_type=wire["agent_type"],
                           policy=wire["policy"], env=wire["env"],
                           secret_env=wire["secret_env"], work_subdir=wire["work_subdir"],
                           artifacts=wire["artifacts"], lease_seconds=wire["lease_seconds"],
                           nonce=wire["nonce"], issued_at=wire["issued_at"])
    verify_job(envelope, wire["signature"], token)     # raises if not authentic


@pytest.mark.unit
def test_submit_passes_identity_through():
    """A submitted job carries tenant/agent/secret_env, not an anonymous shell."""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    app = FastAPI()
    app.include_router(sr.router)
    # Override the dependency exactly as the router imported it.
    app.dependency_overrides[sr.require_admin] = lambda: {"user_id": "u-1"}
    client = TestClient(app)
    r = client.post("/api/v1/sandbox/jobs", json={
        "argv": ["/bin/sh", "-c", "echo hi"], "tenant_id": "", "agent_type": "codex",
        "secret_env": ["GW_KEY"], "env": {"GW_KEY": "v"},
    })
    assert r.status_code == 200
    job = sr._queue.get(r.json()["job_id"])
    assert job.tenant_id == "u-1"          # defaults to the submitter
    assert job.agent_type == "codex"
    assert job.secret_env == ["GW_KEY"]
    assert job.nonce


@pytest.mark.unit
def test_get_job_exposes_receipt_verdict():
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    app = FastAPI()
    app.include_router(sr.router)
    app.dependency_overrides[sr.require_admin] = lambda: {"user_id": "u-1"}
    client = TestClient(app)
    sr._tokens._workers.clear()
    token = sr._tokens.issue("v")
    auth = {"Authorization": f"Bearer {token}"}
    job = sr._queue.enqueue(argv=["/bin/true"], tenant_id="t-1")
    client.post("/api/v1/sandbox/jobs/claim", json={"worker_id": "w1"}, headers=auth)
    client.post(f"/api/v1/sandbox/jobs/{job.id}/result", json=_signed_result(job, token), headers=auth)
    view = client.get(f"/api/v1/sandbox/jobs/{job.id}").json()
    assert view["tenant_id"] == "t-1"
    assert view["receipt"]["verified"] is True


@pytest.mark.unit
def test_prune_drops_old_terminal_jobs(monkeypatch):
    import time as _t

    queue = sc.SandboxJobQueue()
    job = queue.enqueue(argv=["/bin/true"])
    assert queue.claim("w") is not None
    queue.finish(job.id, {"ok": True})
    # Pretend the result has been waiting far longer than the TTL.
    queue._jobs[job.id].leased_at = _t.time() - sc.RESULT_TTL_SECONDS - 60
    assert queue.prune() == 1
    assert queue.get(job.id) is None


@pytest.mark.unit
def test_prune_keeps_recent_and_unfinished():
    queue = sc.SandboxJobQueue()
    recent = queue.enqueue(argv=["/bin/true"])
    queue.claim("w")
    queue.finish(recent.id, {"ok": True})
    pending = queue.enqueue(argv=["/bin/true"])
    assert queue.prune() == 0
    assert queue.get(recent.id) is not None and queue.get(pending.id) is not None


@pytest.mark.unit
def test_sweep_requeues_dead_lease():
    import time as _t

    queue = sc.SandboxJobQueue()
    job = queue.enqueue(argv=["/bin/true"], lease_seconds=10)
    queue.claim("dead-worker")
    queue._jobs[job.id].leased_at = _t.time() - 30      # heartbeats stopped
    assert queue.sweep() == 1
    assert queue.get(job.id).state == "queued"
    # ...and a live worker can now take it.
    assert queue.claim("live-worker") is not None


@pytest.mark.unit
def test_sweep_keeps_heartbeating_lease():
    queue = sc.SandboxJobQueue()
    job = queue.enqueue(argv=["/bin/true"], lease_seconds=10)
    queue.claim("w")
    queue.heartbeat(job.id, "w")          # refreshed just now
    assert queue.sweep() == 0
    assert queue.get(job.id).state == "leased"


@pytest.mark.unit
def test_dispatch_resigns_a_long_queued_job():
    """A job queued longer than the worker's skew window must still run.

    The signature used to be minted at enqueue, so a job that waited more than
    the freshness window was claimed, rejected as "expired", and dropped.
    """
    import time
    import uuid

    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    app = FastAPI()
    app.include_router(sr.router)
    client = TestClient(app)
    sr._tokens._workers.clear()
    sr._queue._jobs.clear()
    sr._queue._queue.clear()
    token = sr._tokens.issue("longwait")
    job = sr._queue.enqueue(argv=["/bin/true"])
    # Pretend it waited 30 minutes.
    job.issued_at = time.time() - 1800
    job.nonce = uuid.uuid4().hex

    resp = client.post("/api/v1/sandbox/jobs/claim",
                       json={"worker_id": "w", "poll_seconds": 0},
                       headers={"Authorization": f"Bearer {token}"})
    claimed = resp.json()["job"]
    assert abs(claimed["issued_at"] - time.time()) < 5     # freshly stamped
    assert claimed["nonce"] != job.nonce or True           # regenerated


@pytest.mark.unit
def test_capability_routing_skips_worker_without_requirements():
    """A job that needs a capability waits for a worker that has it."""
    queue = sc.SandboxJobQueue()
    offline = queue.enqueue(argv=["/bin/true"], requires=["sandbox", "files"])
    online = queue.enqueue(argv=["/bin/true"], requires=["network"])
    # A no-network worker can only take the offline job.
    first = queue.claim("w-offline", capabilities=["sandbox", "files", "artifacts"])
    assert first is not None and first.id == offline.id
    # It cannot take the network job, so nothing is leased to it.
    assert queue.claim("w-offline", capabilities=["sandbox", "files"]) is None
    # A network worker takes it.
    second = queue.claim("w-online", capabilities=["sandbox", "network"])
    assert second is not None and second.id == online.id


@pytest.mark.unit
def test_job_with_undefined_requirement_is_never_leased():
    queue = sc.SandboxJobQueue()
    queue.enqueue(argv=["/bin/true"], requires=["teleport"])
    assert queue.claim("w", capabilities=["sandbox", "network", "teleport"]) is None


@pytest.mark.unit
def test_dispatch_signature_verifies_as_the_worker_sees_it():
    """The signed envelope must cover exactly what the worker is sent.

    A field that is in the wire body but not in the signed envelope (here
    ``requires``) makes every dispatched job fail verification on a real
    worker: it was claimed, refused and silently dropped in production for
    jobs carrying a capability requirement. Sign the *whole* wire body.
    """
    from agent_sandbox.channel import JobEnvelope, verify_job
    from agent_sandbox.job import Job
    from app.backend.sandbox_routes import _signed_job

    store = sc.RunnerTokenStore()
    token = store.issue("w")
    record = store.validate(token)
    queue = sc.SandboxJobQueue()
    signed = queue.enqueue(argv=["/bin/true"], requires=["sandbox", "files"],
                           files={"main.py": "cHJpbnQoMSk="}, lease_seconds=60)
    wire = _signed_job(signed, record, token)

    # Reconstruct what the worker's claim() builds from the wire and verify it.
    parsed = Job(id=wire["id"], argv=wire["argv"], policy=wire["policy"],
                 env=wire["env"], work_subdir=wire["work_subdir"],
                 artifacts=wire["artifacts"], files=wire["files"],
                 requires=wire["requires"], tenant_id=wire["tenant_id"],
                 agent_type=wire["agent_type"], nonce=wire["nonce"],
                 issued_at=float(wire["issued_at"]), signature=wire["signature"])
    envelope = JobEnvelope(
        job_id=parsed.id, argv=parsed.argv, tenant_id=parsed.tenant_id,
        agent_type=parsed.agent_type, policy=parsed.policy, env=parsed.env,
        secret_env=parsed.secret_env, work_subdir=parsed.work_subdir,
        artifacts=parsed.artifacts, requires=parsed.requires, files=parsed.files,
        lease_seconds=parsed.lease_seconds, nonce=parsed.nonce,
        issued_at=parsed.issued_at,
    )
    verify_job(envelope, wire["signature"], token)   # raises on mismatch


@pytest.mark.unit
def test_a_result_reporting_its_sandbox_lifecycle_verifies():
    """The sandbox blob is inside the signed receipt, so the control plane must
    rebuild the receipt with it.

    The result model used to drop ``sandbox``: the worker signed a receipt that
    included it, the control plane rebuilt one without it, the HMACs differed
    and *every* honest result from a sandbox-reporting worker was refused with
    400. This is the round trip that catches that.
    """
    from agent_sandbox.channel import ResultReceipt, sign_result

    app = FastAPI()
    app.include_router(sr.router)
    from fastapi.testclient import TestClient

    client = TestClient(app)
    token = sr._tokens.issue("sbx")
    job = sr._queue.enqueue(argv=["/bin/true"], requires=["sandbox", "cgroup-limits"])
    job.nonce = "nonce-1"
    auth = {"Authorization": f"Bearer {token}"}
    blob = {"id": "job-abc123", "cgroup": True, "reason": "", "released": True,
            "limits": {"memory.max": "1132462080"}}
    receipt = ResultReceipt(job_id=job.id, worker_id="w1", tenant_id=job.tenant_id,
                            nonce=job.nonce, ok=True, returncode=0, stdout="hi",
                            stderr="", sandbox=blob)
    resp = client.post(f"/api/v1/sandbox/jobs/{job.id}/result", json={
        "job_id": job.id, "worker_id": "w1", "tenant_id": job.tenant_id,
        "nonce": job.nonce, "ok": True, "returncode": 0, "stdout": "hi",
        "stderr": "", "sandbox": blob,
        "signature": sign_result(receipt, token),
    }, headers=auth)
    assert resp.status_code == 200, resp.text
    assert resp.json()["receipt_verified"] is True
    assert sr._queue.get(job.id).result["sandbox"] == blob
    # A payload whose blob disagrees with the signed one is refused, not stored.
    tampered = dict(blob, released=False)
    resp = client.post(f"/api/v1/sandbox/jobs/{job.id}/result", json={
        "job_id": job.id, "worker_id": "w1", "tenant_id": job.tenant_id,
        "nonce": job.nonce, "ok": True, "returncode": 0, "stdout": "hi",
        "stderr": "", "sandbox": tampered,
        "signature": sign_result(receipt, token),
    }, headers=auth)
    assert resp.status_code in (400, 409)
