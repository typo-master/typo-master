"""Regression: a recoverable GitHub hiccup must not burn the login state.

Prod 2026-12-27: the callback consumed the state nonce *before* calling GitHub;
when the exchange timed out (500) the user's retry on the same callback URL
got "OAuth state already used". The nonce may only be burned once GitHub has
actually accepted the code.
"""
import pytest


@pytest.mark.unit
def test_state_nonce_survives_a_failed_exchange(client, monkeypatch):
    from app.backend import auth, main as main_module
    from app.backend.oauth_state import create_oauth_state

    monkeypatch.setattr(auth, "GITHUB_CLIENT_ID", "client-abc")
    monkeypatch.setattr(auth, "GITHUB_CLIENT_SECRET", "secret-abc")
    state = create_oauth_state("login")

    async def boom(code):
        raise auth.HTTPException(status_code=400, detail="网络超时")

    # main.py imported these names directly, so patch the bindings it calls.
    monkeypatch.setattr(main_module, "exchange_github_code", boom)
    first = client.get(f"/api/v1/auth/github/callback?code=abc&state={state}")
    assert first.status_code == 400

    # Second attempt with the *same* state must not be rejected as "already used".
    second = client.get(f"/api/v1/auth/github/callback?code=abc&state={state}")
    assert second.status_code == 400
    assert "already used" not in second.text

    # Only after a successful exchange does the state become single-use.
    async def ok(code):
        return "gho_token"

    async def scopes(_token):
        return ["read:user"]

    async def user(_token):
        return {"github_id": 1, "username": "u", "display_name": "U",
                "avatar_url": "", "email": None, "bio": None}

    monkeypatch.setattr(main_module, "exchange_github_code", ok)
    monkeypatch.setattr(main_module, "get_github_token_scopes", scopes)
    monkeypatch.setattr(main_module, "get_github_user_info", user)

    # Storage stub: the login path upserts a user + account row.
    def get_or_create_user(*args, **kwargs):
        return {"user_id": args[0], "username": args[3]}

    def upsert_github_account(*args, **kwargs):
        return {"account_id": "acct-1"}

    monkeypatch.setattr(main_module._storage, "get_or_create_user", get_or_create_user, raising=False)
    monkeypatch.setattr(main_module._storage, "upsert_github_account", upsert_github_account, raising=False)
    third = client.get(f"/api/v1/auth/github/callback?code=abc&state={state}")
    assert third.status_code == 200, third.text
    fourth = client.get(f"/api/v1/auth/github/callback?code=abc&state={state}")
    assert fourth.status_code == 400
    assert "already used" in fourth.text
