"""The open workspace surface needs a rate limit and per-user quotas.

These routes are available to every logged-in user and the service has no
global limiter. The limits here are what stop one account from filling the
shared staging disk or the worker queue with scripted requests.
"""
import io
import zipfile

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient


def _zip():
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as archive:
        archive.writestr("main.py", "print(1)")
    return buf.getvalue()


def _app(monkeypatch, create_limit):
    import app.backend.workspace_routes as routes

    monkeypatch.setattr(routes, "_RATE_LIMITS", {**routes._RATE_LIMITS,
                                                "create": create_limit})
    routes._RATE_BUCKETS.clear()
    app = FastAPI()
    app.include_router(routes.router)
    app.dependency_overrides[routes.require_login] = lambda: {
        "user_id": "alice", "username": "alice",
    }

    class _Store:
        def create(self, *, user_id, name, payload, filename):
            from app.backend.workspaces import Workspace

            return Workspace(workspace_id="w1", user_id=user_id, name=name,
                             file_count=1)

    monkeypatch.setattr(routes, "get_workspace_store", lambda: _Store())
    return TestClient(app)


@pytest.mark.unit
def test_upload_is_rate_limited_per_user(monkeypatch):
    client = _app(monkeypatch, create_limit=2)
    body = {"name": "p"}
    files = {"file": ("p.zip", _zip(), "application/zip")}
    assert client.post("/api/v1/workspaces", data=body, files=files).status_code == 200
    assert client.post("/api/v1/workspaces", data=body, files=files).status_code == 200
    refused = client.post("/api/v1/workspaces", data=body, files=files)
    assert refused.status_code == 429
    assert "too many requests" in refused.json()["detail"]
