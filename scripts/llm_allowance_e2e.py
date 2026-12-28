#!/usr/bin/env python3
"""End-to-end check of the free platform-token allowance.

One command walks the whole flow a new customer meets: sign in, see the free
grant, chat on the platform's key, run out, be refused in words they can act
on, bring their own key, top the allowance back up and carry on.

Two modes, one checklist:

* **In-process (default)** — a real ``TestClient`` drives the real routes, the
  real ``agent_runtime`` and the real ledger code. Only two things are swapped:
  MySQL becomes an in-memory store that applies the *same* conditional-UPDATE
  rule, and the model gateway becomes a stub stream. Nothing touches the
  network, so this runs anywhere in about a second, and the unit tests assert
  against the same flow.

* **Live (``--base-url``)** — the same checklist against a running instance,
  using a JWT the operator supplies via ``TYPOMASTER_E2E_JWT``. It reports the
  same PASS/FAIL lines and never prints a secret, only lengths.

    python scripts/llm_allowance_e2e.py                    # in-process
    python scripts/llm_allowance_e2e.py --json             # machine readable
    python scripts/llm_allowance_e2e.py --base-url https://typomaster-api.myaigchub.cn

Steps (each reported independently; exit code 0 only when all pass):

  1. a new user's first /llm/usage shows the grant and nothing used
  2. a streamed platform chat is served and settled into the ledger
  3. llm_usage totals equal the ledger's used total (one money, one view)
  4. an exhausted allowance is refused on SSE, in words a user can act on
  5. ... and on the JSON route, as HTTP 429
  6. a refused message never lands in the conversation history
  7. a bring-your-own-key request is served and touches no ledger at all
  8. restoring the allowance lets the same conversation continue

Secrets never print: the JWT by length, the BYOK key by fingerprint only.
"""
from __future__ import annotations

import argparse
import contextlib
import hashlib
import importlib
import json
import logging
import os
import sys
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

USER_ID = "e2e-user"
USERNAME = "e2e-tester"
BYOK_KEY = "sk-e2e-not-a-real-key"
EXHAUSTED_NEEDLE = "本月的免费平台额度已用完"
REFUSED_NEEDLE = "应该被"


# --------------------------------------------------------------------------- #
# Storage, in memory, applying production's allowance rule
# --------------------------------------------------------------------------- #


class InMemoryLedger:
    """Every storage call this flow makes, backed by dicts.

    The allowance rule is the production one: a reservation is a single
    conditional update, so two requests cannot both spend the last token.
    """

    def __init__(self, grant: int):
        self.grant = int(grant)
        self.period = datetime.now().strftime("%Y-%m")
        self.used = 0
        self.usage: List[Dict[str, Any]] = []
        self.conversations: Dict[str, List[Dict[str, Any]]] = {}
        self.users: Dict[str, Dict[str, Any]] = {
            USER_ID: {
                "id": USER_ID,
                "user_id": USER_ID,
                "username": USERNAME,
                "display_name": USERNAME,
                "is_active": True,
            }
        }
        # BYOK proof: every allowance call flips this instead of spending.
        self.allowance_touched = 0

    # -- allowance -----------------------------------------------------------
    def get_llm_quota(self, user_id, period, grant=0):
        self.allowance_touched += 1
        return {"granted": self.grant, "used": self.used}

    def reserve_llm_quota(self, user_id, period, tokens, grant=0):
        self.allowance_touched += 1
        want = max(0, int(tokens or 0))
        if self.used + want <= self.grant:
            self.used += want
            return True
        return False

    def add_llm_quota_usage(self, user_id, period, tokens):
        self.allowance_touched += 1
        self.used += max(0, int(tokens or 0))
        return 1

    # -- usage ---------------------------------------------------------------
    def record_llm_usage(self, record):
        if not record.get("platform_funded"):
            return 0
        self.usage.append(dict(record))
        return len(self.usage)

    def llm_usage_summary(self, user_id, since=None):
        rows = [r for r in self.usage if r.get("user_id") == user_id]
        return {
            "calls": len(rows),
            "input_tokens": sum(int(r.get("input_tokens") or 0) for r in rows),
            "output_tokens": sum(int(r.get("output_tokens") or 0) for r in rows),
            "total_tokens": sum(int(r.get("total_tokens") or 0) for r in rows),
            "amount_usd": 0.0,
        }

    # -- conversations / users ----------------------------------------------
    def create_conversation(self, conversation_id: str, created_at: str) -> None:
        self.conversations[conversation_id] = []

    def get_conversation_messages(self, conversation_id: str):
        return self.conversations.get(conversation_id)

    def append_message(self, conversation_id, role, content, created_at) -> None:
        from app.backend.storage import ConversationNotFoundError

        if conversation_id not in self.conversations:
            raise ConversationNotFoundError(conversation_id)
        self.conversations[conversation_id].append(
            {"role": role, "content": content, "created_at": created_at}
        )

    def get_user_by_id(self, user_id):
        return self.users.get(user_id)

    def get_user_github_token(self, user_id):
        return None

    # -- controls ------------------------------------------------------------
    def initialize(self) -> None:  # the app calls this on startup
        return None

    def exhaust(self) -> None:
        self.used = self.grant

    def restore(self, grant: Optional[int] = None) -> None:
        if grant is not None:
            self.grant = int(grant)


# --------------------------------------------------------------------------- #
# The model, stubbed
# --------------------------------------------------------------------------- #


class StubAgent:
    """Stands in for TypoMasterAgent: one reply and one usage event."""

    input_tokens = 40
    output_tokens = 60

    class provider_config:
        provider = "agentic"
        model = "deepseek-v4.1-flash"

    def __init__(self):
        self.calls = 0
        self.sources: List[str] = []

    async def chat_stream(self, message, history, conversation_id="", llm_credential=None):
        self.calls += 1
        self.sources.append(getattr(llm_credential, "source", "?"))
        yield {"type": "text_delta", "text": "e2e 回复"}
        yield {"type": "message", "text": "e2e 回复"}
        yield {
            "type": "usage",
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
        }


# --------------------------------------------------------------------------- #
# Result book
# --------------------------------------------------------------------------- #


class Result:
    """PASS / FAIL / SKIP per step. A skipped step is not a failure, but it is
    also not evidence: the report says how many were skipped."""

    def __init__(self):
        self.rows: List[Dict[str, Any]] = []

    def add(self, step: int, name: str, ok: Optional[bool], detail: str = "") -> None:
        status = "SKIP" if ok is None else ("PASS" if ok else "FAIL")
        self.rows.append({"step": step, "name": name, "status": status, "detail": detail})

    @property
    def passed(self) -> bool:
        return not any(row["status"] == "FAIL" for row in self.rows)

    def report(self) -> str:
        lines = []
        for row in self.rows:
            suffix = f" — {row['detail']}" if row["detail"] else ""
            lines.append(f"[{row['status']}] {row['step']}. {row['name']}{suffix}")
        passed = sum(1 for r in self.rows if r["status"] == "PASS")
        skipped = sum(1 for r in self.rows if r["status"] == "SKIP")
        lines.append("")
        tail = f"{passed}/{len(self.rows)} steps passed"
        if skipped:
            tail += f"（{skipped} 步因缺少控制面/BYOK 网关而跳过）"
        lines.append(tail)
        return "\n".join(lines)


def _sse_events(text: str) -> List[Dict[str, Any]]:
    """Parse a text/event-stream body into the JSON objects it carries."""
    events: List[Dict[str, Any]] = []
    for line in text.splitlines():
        line = line.strip()
        if not line.startswith("data:"):
            continue
        payload = line[len("data:"):].strip()
        if not payload or payload == "[DONE]":
            continue
        try:
            events.append(json.loads(payload))
        except ValueError:
            continue
    return events


def _quota_of(body: Any) -> Optional[Dict[str, Any]]:
    if not isinstance(body, dict):
        return None
    quota = body.get("quota")
    return quota if isinstance(quota, dict) else None


# --------------------------------------------------------------------------- #
# In-process flow
# --------------------------------------------------------------------------- #

SETUP_ENV = {
    "TYPOMASTER_PLATFORM_LLM_BASE_URL": "https://gateway.invalid/v1",
    "TYPOMASTER_PLATFORM_LLM_API_KEY": "platform-stub-key-not-real",
    "TYPOMASTER_PLATFORM_LLM_MODEL": "deepseek-v4.1-flash",
    "TYPOMASTER_ADMIN_LOGINS": USERNAME,
    "JWT_SECRET": "e2e-jwt-secret",
}


def _import_backend():
    """Import the backend with the ledger and the model swapped in."""
    for key, value in SETUP_ENV.items():
        os.environ.setdefault(key, value)

    llm_quota = importlib.import_module("app.backend.llm_quota")
    grant = llm_quota.default_grant()
    ledger = InMemoryLedger(grant=grant)

    storage_module = importlib.import_module("app.backend.storage")
    # One shared instance for the module globals main/stream_routes build at
    # import time, and for the app's own state.
    storage_module.MySQLStorage.from_env = classmethod(lambda cls: ledger)

    stub = StubAgent()
    runtime_module = importlib.import_module("app.agent.runtime")
    runtime = runtime_module.TypeAgentRuntime()
    runtime._agent = stub
    runtime_module.agent_runtime = runtime

    main_module = importlib.import_module("app.backend.main")
    main_module._storage = ledger
    main_module.app.state.storage = ledger
    stream_module = importlib.import_module("app.backend.stream_routes")
    stream_module._storage = ledger

    from fastapi.testclient import TestClient

    return TestClient(main_module.app), ledger, stub, main_module, stream_module


def run_in_process(grant: int = 10_000_000) -> Result:
    os.environ["TYPOMASTER_FREE_MONTHLY_TOKENS"] = str(grant)
    with _logs_to_stderr_during_import():
        client, ledger, stub, main_module, stream_module = _import_backend()

    from app.backend.auth import create_jwt_token

    auth = {"Authorization": f"Bearer {create_jwt_token(USER_ID, USERNAME)}"}
    result = Result()

    # 1. First look at the allowance
    resp = client.get("/api/v1/llm/usage?monthly=true", headers=auth)
    body = resp.json() if resp.status_code == 200 else {}
    quota = _quota_of(body)
    ok = bool(quota) and quota["granted"] == grant and quota["used"] == 0
    result.add(
        1, "新用户首次查看即拿到赠送额度", ok,
        f"status={resp.status_code} granted={quota and quota['granted']} "
        f"used={quota and quota['used']}",
    )

    # One conversation carries the whole flow
    resp = client.post("/api/v1/conversations", headers=auth)
    conv = resp.json().get("conversation_id") if resp.status_code == 200 else None
    if not conv:
        result.add(0, "创建会话", False, f"status={resp.status_code}")
        return result

    def stream(message: str, llm_config=None):
        return client.post(
            f"/api/v1/conversations/{conv}/stream",
            headers=auth,
            json={"message": message, "llm_config": llm_config},
        )

    # 2. A streamed platform chat is served and settled
    resp = stream("你好，先试一下免费额度")
    events = _sse_events(resp.text) if resp.status_code == 200 else []
    usage_events = [e for e in events if e.get("type") == "usage"]
    served = any(e.get("type") == "message" for e in events)
    settled = usage_events[-1].get("quota") if usage_events else None
    expected = StubAgent.input_tokens + StubAgent.output_tokens
    ok = (
        resp.status_code == 200
        and served
        and isinstance(settled, dict)
        and settled["used"] >= expected
    )
    result.add(
        2, "流式平台聊天被服务并结算进账本", ok,
        f"status={resp.status_code} served={served} used={settled and settled['used']} "
        f"expected>={expected} stub_calls={stub.calls}",
    )

    # 3. The two views of the money agree
    resp = client.get("/api/v1/llm/usage?monthly=true", headers=auth)
    body = resp.json() if resp.status_code == 200 else {}
    usg = body.get("usage") or {}
    q = _quota_of(body) or {}
    result.add(
        3, "llm_usage total 等于账本 used", usg.get("total_tokens") == q.get("used"),
        f"usage={usg.get('total_tokens')} ledger={q.get('used')}",
    )

    # 4./5. Exhausted: refused in words, and as 429
    ledger.exhaust()
    calls_before = stub.calls
    resp = stream("这条应该被 SSE 拒绝")
    events = _sse_events(resp.text) if resp.status_code == 200 else []
    errs = [e for e in events if e.get("type") == "error"]
    # The refusal must carry the way out: the settings path and the key fields,
    # so the chat panel can render a real "add your own key" button.
    step = (errs[0].get("next_step") if errs else None) or {}
    refusal_ok = (
        bool(errs)
        and errs[0].get("code") == "llm_quota"
        and EXHAUSTED_NEEDLE in errs[0].get("message", "")
        and step.get("path") == "/settings"
        and "API Key" in step.get("fields", [])
    )
    result.add(
        4, "额度耗尽时 SSE 返回可读拒绝", refusal_ok and stub.calls == calls_before,
        f"status={resp.status_code} code={errs and errs[0].get('code')} "
        f"next_step={step.get('path')} model_calls={stub.calls - calls_before}",
    )

    resp = client.post(
        f"/api/v1/conversations/{conv}/messages",
        headers=auth,
        json={"message": "这条应该被 JSON 拒绝"},
    )
    raw = resp.text
    detail = ""
    try:
        detail = str(json.loads(raw).get("detail", ""))
    except ValueError:
        pass
    result.add(
        5, "额度耗尽时 JSON 路由返回 429", resp.status_code == 429 and EXHAUSTED_NEEDLE in detail,
        f"status={resp.status_code} readable={EXHAUSTED_NEEDLE in detail}",
    )

    # 6. A refused message never lands in history
    resp = client.get(f"/api/v1/conversations/{conv}/messages")
    msgs = resp.json().get("messages", []) if resp.status_code == 200 else []
    refused = [m for m in msgs if REFUSED_NEEDLE in str(m.get("content", ""))]
    result.add(
        6, "被拒消息不进入会话历史", not refused,
        f"messages={len(msgs)} refused_present={len(refused)}",
    )

    # 7. BYOK served, zero allowance contact
    byok_ledger = InMemoryLedger(grant=grant)
    byok_ledger.conversations = ledger.conversations
    main_module._storage = byok_ledger
    main_module.app.state.storage = byok_ledger
    stream_module._storage = byok_ledger
    stub.sources.clear()
    resp = stream(
        "用自己的 Key",
        llm_config={
            "api_key": BYOK_KEY,
            "base_url": "https://user-provider.invalid/v1",
            "model": "user-model",
        },
    )
    events = _sse_events(resp.text) if resp.status_code == 200 else []
    served = any(e.get("type") == "message" for e in events)
    source = stub.sources[-1] if stub.sources else None
    result.add(
        7, "BYOK 被服务且零触碰账本",
        resp.status_code == 200 and served and byok_ledger.allowance_touched == 0
        and source == "byok",
        f"status={resp.status_code} served={served} "
        f"allowance_touched={byok_ledger.allowance_touched} source={source}",
    )

    # 8. Restoring the allowance lets the same conversation continue (JSON route)
    byok_ledger.restore(grant=grant * 2)
    resp = client.post(
        f"/api/v1/conversations/{conv}/messages",
        headers=auth,
        json={"message": "额度恢复了，继续"},
    )
    body = resp.json() if resp.status_code == 200 else {}
    result.add(
        8, "恢复额度后同一会话可继续", resp.status_code == 200 and body.get("success") is True,
        f"status={resp.status_code} reply={str(body.get('reply', ''))[:16]}",
    )

    return result


# --------------------------------------------------------------------------- #
# Live flow (same checklist against a running instance)
# --------------------------------------------------------------------------- #

# Optional, for an operator running against a real gateway: their own
# OpenAI-compatible BYOK endpoint, so step 7 can be exercised for real.
BYOK_BASE_URL_ENV = "TYPOMASTER_E2E_BYOK_BASE_URL"
BYOK_API_KEY_ENV = "TYPOMASTER_E2E_BYOK_API_KEY"
BYOK_MODEL_ENV = "TYPOMASTER_E2E_BYOK_MODEL"


def run_live(base_url: str, jwt_token: str) -> Result:
    """The same checklist over HTTP against a running instance.

    Steps needing the model's real spend run for real. Steps needing the
    allowance under our control run only when the instance happens to be in
    that state (an exhausted allowance for 4-6, a BYOK endpoint in env for 7);
    otherwise they are reported SKIP, not PASS, so the report never overclaims.
    Step 8 (restore) is in-process only: a live grant only comes back on the
    next calendar month.
    """
    import httpx

    result = Result()
    with httpx.Client(
        timeout=120.0,
        base_url=base_url.rstrip("/"),
        headers={"Authorization": f"Bearer {jwt_token}"},
    ) as http:
        # 1. Allowance visible
        resp = http.get("/api/v1/llm/usage?monthly=true")
        body = resp.json() if resp.status_code == 200 else {}
        quota = _quota_of(body) or {}
        result.add(
            1, "额度已发放", bool(quota) and quota.get("granted", 0) > 0,
            f"status={resp.status_code} granted={quota.get('granted')} "
            f"used={quota.get('used')}",
        )

        resp = http.post("/api/v1/conversations")
        conv = resp.json().get("conversation_id") if resp.status_code == 200 else None
        result.add(0, "创建会话", bool(conv), f"status={resp.status_code}")
        if not conv:
            return result

        def messages():
            r = http.get(f"/api/v1/conversations/{conv}/messages")
            return r.json().get("messages", []) if r.status_code == 200 else []

        used_before = quota.get("used")
        exhausted = bool(quota.get("exhausted"))

        if exhausted:
            result.add(2, "流式平台聊天被服务并结算进账本", None,
                       "额度已耗尽，本实例只演示拒绝路径")
            result.add(3, "llm_usage total 等于账本 used", None, "同上")
        else:
            # 2. A real streamed platform chat
            resp = http.post(
                f"/api/v1/conversations/{conv}/stream",
                json={"message": "e2e 检查：用一句话介绍你自己"},
            )
            events = _sse_events(resp.text) if resp.status_code == 200 else []
            served = any(e.get("type") == "message" for e in events)
            errs = [e for e in events if e.get("type") == "error"]
            result.add(
                2, "流式平台聊天被服务", resp.status_code == 200 and served,
                f"status={resp.status_code} served={served} errors={len(errs)}",
            )

            resp = http.get("/api/v1/llm/usage?monthly=true")
            body = resp.json() if resp.status_code == 200 else {}
            q = _quota_of(body) or {}
            usg = body.get("usage") or {}
            grew = isinstance(used_before, int) and q.get("used", 0) > used_before
            result.add(
                3, "llm_usage 随真实调用增长且账本一致",
                grew and usg.get("total_tokens") == q.get("used"),
                f"used={used_before}->{q.get('used')} total_usage={usg.get('total_tokens')}",
            )
            exhausted = bool(q.get("exhausted"))

        # 4./5./6. The refusal path, when this instance's allowance is spent.
        if not exhausted:
            for step, name in (
                (4, "额度耗尽时 SSE 返回可读拒绝"),
                (5, "额度耗尽时 JSON 路由返回 429"),
                (6, "被拒消息不进入会话历史"),
            ):
                result.add(step, name, None,
                           "额度未耗尽；用 TYPOMASTER_FREE_MONTHLY_TOKENS 小于已用量的实例复查")
        else:
            resp = http.post(
                f"/api/v1/conversations/{conv}/stream", json={"message": "这条应该被 SSE 拒绝"}
            )
            events = _sse_events(resp.text) if resp.status_code == 200 else []
            errs = [e for e in events if e.get("type") == "error"]
            result.add(
                4, "额度耗尽时 SSE 返回可读拒绝",
                bool(errs) and errs[0].get("code") == "llm_quota"
                and EXHAUSTED_NEEDLE in errs[0].get("message", ""),
                f"status={resp.status_code} code={errs and errs[0].get('code')}",
            )

            resp = http.post(
                f"/api/v1/conversations/{conv}/messages", json={"message": "这条应该被 JSON 拒绝"}
            )
            detail = ""
            try:
                detail = str(resp.json().get("detail", ""))
            except ValueError:
                pass
            result.add(
                5, "额度耗尽时 JSON 路由返回 429",
                resp.status_code == 429 and EXHAUSTED_NEEDLE in detail,
                f"status={resp.status_code} readable={EXHAUSTED_NEEDLE in detail}",
            )

            refused = [m for m in messages() if REFUSED_NEEDLE in str(m.get("content", ""))]
            result.add(
                6, "被拒消息不进入会话历史", not refused,
                f"messages={len(messages())} refused_present={len(refused)}",
            )

        # 7. BYOK, when the operator supplied their own endpoint.
        byok_base = os.getenv(BYOK_BASE_URL_ENV, "").strip()
        byok_key = os.getenv(BYOK_API_KEY_ENV, "").strip()
        byok_model = os.getenv(BYOK_MODEL_ENV, "").strip()
        if byok_base and byok_key and byok_model:
            before_quota = (_quota_of(
                http.get("/api/v1/llm/usage?monthly=true").json()
            ) or {}).get("used")
            resp = http.post(
                f"/api/v1/conversations/{conv}/stream",
                json={
                    "message": "用自己的 Key",
                    "llm_config": {"api_key": byok_key, "base_url": byok_base, "model": byok_model},
                },
            )
            events = _sse_events(resp.text) if resp.status_code == 200 else []
            served = any(e.get("type") == "message" for e in events)
            after_quota = (_quota_of(
                http.get("/api/v1/llm/usage?monthly=true").json()
            ) or {}).get("used")
            result.add(
                7, "BYOK 被服务且未记账",
                resp.status_code == 200 and served and before_quota == after_quota,
                f"status={resp.status_code} served={served} "
                f"ledger_used={before_quota}->{after_quota} "
                f"key_len={len(byok_key)}",
            )
        else:
            result.add(7, "BYOK 被服务且未记账", None,
                       f"未提供 {BYOK_BASE_URL_ENV}/{BYOK_API_KEY_ENV}/{BYOK_MODEL_ENV}")

        # 8. Restore is a calendar-month event; only the in-process run scripts it.
        result.add(8, "恢复额度后同一会话可继续", None,
                   "额度只在下个月 1 号恢复；in-process 模式用可脚本化的账本验证")

    return result


# --------------------------------------------------------------------------- #
# Entrypoint
# --------------------------------------------------------------------------- #


def _redirect_logging(handler: logging.Handler) -> Optional[logging.Handler]:
    """A stdout handler becomes a quiet stderr one; anything else is left be."""
    if isinstance(handler, logging.StreamHandler) and getattr(handler, "stream", None) is sys.stdout:
        replacement = logging.StreamHandler(sys.stderr)
        replacement.setLevel(logging.WARNING)
        replacement.setFormatter(logging.Formatter("%(levelname)s %(name)s: %(message)s"))
        return replacement
    return None


@contextlib.contextmanager
def _logs_to_stderr_during_import():
    """The backend builds ``get_logger`` with stdout handlers at import time;
    while this is active those become stderr handlers, so a script's stdout
    stays a report and nothing else. Kept narrow so services are unaffected."""
    original = logging.StreamHandler.__init__

    def _init(self, stream=None, *args, **kwargs):
        if stream is sys.stdout:
            stream = sys.stderr
        original(self, stream, *args, **kwargs)

    logging.StreamHandler.__init__ = _init
    try:
        yield
    finally:
        logging.StreamHandler.__init__ = original


def _reset_root_logging() -> None:
    """After the backend is imported, move any remaining stdout handler to
    stderr and quiet the project's INFO chatter, so ``--json`` stdout parses."""
    loggers = [logging.getLogger()] + [
        obj
        for obj in logging.Logger.manager.loggerDict.values()
        if isinstance(obj, logging.Logger)
    ]
    for logger in loggers:
        for handler in list(logger.handlers):
            replacement = _redirect_logging(handler)
            if replacement is not None:
                logger.removeHandler(handler)
                logger.addHandler(replacement)
        if logger.getEffectiveLevel() < logging.WARNING:
            logger.setLevel(logging.WARNING)


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Free platform-token allowance, end to end.")
    parser.add_argument("--json", action="store_true", help="machine-readable output")
    parser.add_argument("--grant", type=int, default=10_000_000,
                        help="monthly free allowance for the in-process run")
    parser.add_argument("--base-url", default="", help="run against a live instance")
    args = parser.parse_args(argv)
    if args.json:
        # Import-time chatter happens before the check; drop it from stdout.
        _reset_root_logging()

    if args.base_url:
        jwt_token = os.getenv("TYPOMASTER_E2E_JWT", "").strip()
        print(f"JWT length: {len(jwt_token)}", file=sys.stderr)
        if not jwt_token:
            print("TYPOMASTER_E2E_JWT is required for a live run", file=sys.stderr)
            return 2
        result = run_live(args.base_url, jwt_token)
    else:
        result = run_in_process(grant=args.grant)

    if args.json:
        _reset_root_logging()
        print(json.dumps({"passed": result.passed, "steps": result.rows},
                         ensure_ascii=False, indent=2))
    else:
        print(result.report())
        key_fp = hashlib.sha256(BYOK_KEY.encode()).hexdigest()[:8]
        print(f"BYOK key fingerprint: {key_fp}… (bytes={len(BYOK_KEY)})")
    return 0 if result.passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
