"""GitHub OAuth calls must survive a slow/failed edge.

Prod incident 2026-12-27: a real callback returned 500 because
``exchange_github_code`` used httpx's default 5s total timeout with no retry,
and github.com's edge was intermittently slow. These tests pin the contract:
explicit connect/read timeouts, a few retries with backoff, and a readable
HTTPException instead of a raw traceback.
"""
import asyncio

import httpx
import pytest
from fastapi import HTTPException

from app.backend import auth


def _run(coro):
    return asyncio.run(coro)


@pytest.mark.unit
def test_exchange_code_timeouts_are_explicit(monkeypatch):
    """The client must not fall back to httpx's 5s default."""
    seen = {}

    class FakeClient:
        def __init__(self, **kwargs):
            seen.update(kwargs)
        async def __aenter__(self):
            return self
        async def __aexit__(self, *exc):
            return False
        async def post(self, url, **kwargs):
            return httpx.Response(200, json={"access_token": "gho_x"},
                                  request=httpx.Request("POST", url))

    monkeypatch.setattr(auth.httpx, "AsyncClient", FakeClient)
    token = _run(auth.exchange_github_code("code"))
    assert token == "gho_x"
    timeout = seen.get("timeout")
    assert isinstance(timeout, httpx.Timeout)
    assert timeout.connect is not None and timeout.connect >= 5
    assert timeout.read is not None and timeout.read >= 10


@pytest.mark.unit
def test_exchange_code_retries_a_timeout_then_succeeds(monkeypatch):
    attempts = {"n": 0}

    class FakeClient:
        def __init__(self, **kwargs):
            pass
        async def __aenter__(self):
            return self
        async def __aexit__(self, *exc):
            return False
        async def post(self, url, **kwargs):
            attempts["n"] += 1
            if attempts["n"] < 3:
                raise httpx.ReadTimeout("slow edge", request=httpx.Request("POST", url))
            return httpx.Response(200, json={"access_token": "gho_retry"},
                                  request=httpx.Request("POST", url))

    async def no_sleep(_seconds):
        return None

    monkeypatch.setattr(auth.httpx, "AsyncClient", FakeClient)
    monkeypatch.setattr(auth.asyncio, "sleep", no_sleep)
    assert _run(auth.exchange_github_code("code")) == "gho_retry"
    assert attempts["n"] == 3


@pytest.mark.unit
def test_exchange_code_failure_is_a_readable_400(monkeypatch):
    class FakeClient:
        def __init__(self, **kwargs):
            pass
        async def __aenter__(self):
            return self
        async def __aexit__(self, *exc):
            return False
        async def post(self, url, **kwargs):
            raise httpx.ConnectTimeout("no route", request=httpx.Request("POST", url))

    async def no_sleep(_seconds):
        return None

    monkeypatch.setattr(auth.httpx, "AsyncClient", FakeClient)
    monkeypatch.setattr(auth.asyncio, "sleep", no_sleep)
    with pytest.raises(HTTPException) as exc:
        _run(auth.exchange_github_code("code"))
    assert exc.value.status_code == 400
    assert "GitHub" in str(exc.value.detail)


@pytest.mark.unit
def test_user_info_timeouts_are_explicit_and_errors_readable(monkeypatch):
    seen = {}

    class FakeClient:
        def __init__(self, **kwargs):
            seen.update(kwargs)
        async def __aenter__(self):
            return self
        async def __aexit__(self, *exc):
            return False
        async def get(self, url, **kwargs):
            raise httpx.ReadTimeout("slow", request=httpx.Request("GET", url))

    async def no_sleep(_seconds):
        return None

    monkeypatch.setattr(auth.httpx, "AsyncClient", FakeClient)
    monkeypatch.setattr(auth.asyncio, "sleep", no_sleep)
    with pytest.raises(HTTPException) as exc:
        _run(auth.get_github_user_info("gho_x"))
    assert exc.value.status_code == 400
    assert isinstance(seen.get("timeout"), httpx.Timeout)


@pytest.mark.unit
def test_failover_uses_configured_edge_with_sni_and_host(monkeypatch):
    """When the DNS-pinned edge is unreachable, the call must go out through the
    configured backup IP while still presenting Host/SNI github.com."""
    monkeypatch.setenv("GITHUB_EDGE_IPS", "https://github.com=20.27.177.113")
    monkeypatch.setattr(auth, "GITHUB_HTTP_RETRIES", 1)
    sent = {}

    class FakeClient:
        def __init__(self, **kwargs):
            pass
        async def __aenter__(self):
            return self
        async def __aexit__(self, *exc):
            return False
        def build_request(self, method, url, headers=None, **kwargs):
            sent["method"], sent["url"], sent["headers"] = method, url, dict(headers or {})
            req = httpx.Request(method, url, headers=headers or {})
            sent["req"] = req
            return req
        async def send(self, request):
            sent["sni"] = request.extensions.get("sni_hostname")
            return httpx.Response(200, json={"access_token": "gho_edge"}, request=request)
        async def post(self, url, **kwargs):
            raise httpx.ConnectTimeout("pinned edge dead", request=httpx.Request("POST", url))

    monkeypatch.setattr(auth.httpx, "AsyncClient", FakeClient)

    async def no_sleep(_s):
        return None
    monkeypatch.setattr(auth.asyncio, "sleep", no_sleep)
    assert _run(auth.exchange_github_code("code")) == "gho_edge"
    assert sent["url"].startswith("https://20.27.177.113/login/oauth/access_token")
    assert sent["headers"]["Host"] == "github.com"
    assert sent["sni"] == "github.com"


@pytest.mark.unit
def test_no_failover_entries_keeps_the_readable_error(monkeypatch):
    monkeypatch.delenv("GITHUB_EDGE_IPS", raising=False)
    monkeypatch.setattr(auth, "GITHUB_HTTP_RETRIES", 1)

    class FakeClient:
        def __init__(self, **kwargs):
            pass
        async def __aenter__(self):
            return self
        async def __aexit__(self, *exc):
            return False
        async def post(self, url, **kwargs):
            raise httpx.ConnectTimeout("dead", request=httpx.Request("POST", url))

    monkeypatch.setattr(auth.httpx, "AsyncClient", FakeClient)
    with pytest.raises(HTTPException) as exc:
        _run(auth.exchange_github_code("code"))
    assert exc.value.status_code == 400
    assert "无法连接 GitHub" in exc.value.detail


@pytest.mark.unit
def test_failover_comes_first_and_shares_one_total_budget(monkeypatch):
    """A dead pinned edge must fail over immediately, not after 3 timeouts, and
    the whole call stays inside GITHUB_TOTAL_TIMEOUT. Prod measured 57s before
    this budget existed, and 3 dead direct attempts before any failover."""
    monkeypatch.setenv("GITHUB_EDGE_IPS", "https://github.com=20.27.177.113,140.82.112.4")
    monkeypatch.setattr(auth, "GITHUB_HTTP_RETRIES", 3)
    monkeypatch.setattr(auth, "GITHUB_TOTAL_TIMEOUT", 20)
    clock = {"t": 1000.0}
    order = {"direct": 0, "edge": 0, "timeouts": []}

    class FakeClock:
        @staticmethod
        def monotonic():
            return clock["t"]

    class FakeClient:
        def __init__(self, **kwargs):
            pass
        async def __aenter__(self):
            return self
        async def __aexit__(self, *exc):
            return False
        def build_request(self, method, url, headers=None, **kwargs):
            order["timeouts"].append(kwargs.get("timeout"))
            return httpx.Request(method, url, headers=headers or {})
        async def send(self, request):
            order["edge"] += 1
            clock["t"] += 15.0  # this edge burned 15s of the budget
            raise httpx.ReadTimeout("dead edge", request=request)
        async def post(self, url, timeout=None, **kwargs):
            order["direct"] += 1
            order["timeouts"].append(timeout)
            clock["t"] += 15.0  # the pinned edge is just as dead
            raise httpx.ReadTimeout("pinned edge", request=httpx.Request("POST", url))

    async def no_sleep(_s):
        return None

    monkeypatch.setattr(auth, "time", FakeClock)
    monkeypatch.setattr(auth.httpx, "AsyncClient", FakeClient)
    monkeypatch.setattr(auth.asyncio, "sleep", no_sleep)
    with pytest.raises(HTTPException) as exc:
        _run(auth.exchange_github_code("code"))
    assert exc.value.status_code == 400
    # direct attempt -> edge attempt, then the 20s budget is gone: no second direct.
    assert order["direct"] == 1 and order["edge"] == 1
    edge_timeout = order["timeouts"][-1]
    assert isinstance(edge_timeout, httpx.Timeout)
    assert edge_timeout.read <= 5.0 and edge_timeout.connect <= 5.0
