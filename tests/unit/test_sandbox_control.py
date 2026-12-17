"""Sandbox control plane: token auth, queue semantics, and a runner round trip."""
import os

import pytest
from fastapi import FastAPI

from app.backend import sandbox_control as sc
from app.backend import sandbox_routes as sr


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
    reported = client.post(f"/api/v1/sandbox/jobs/{job.id}/result", json={
        "job_id": job.id, "ok": result.ok, "returncode": result.returncode,
        "stdout": result.stdout, "stderr": result.stderr,
        "timed_out": result.timed_out, "sandboxed": result.sandboxed,
    }, headers=auth)
    assert reported.status_code == 200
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
    r = client.post(f"/api/v1/sandbox/jobs/{job.id}/result", json={
        "job_id": job.id, "ok": True, "returncode": 0, "stdout": "", "stderr": "",
        "artifacts": {"out.txt": {"text": "hello"}},
    }, headers=auth)
    assert r.status_code == 200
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
