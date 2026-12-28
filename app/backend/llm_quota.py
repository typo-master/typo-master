"""Free platform-token allowance: the math, separate from the ledger.

Every product user gets a fixed allowance of platform-funded tokens each
calendar month so they can try the product without pasting a key. Past the
allowance the platform refuses and points them at bring-your-own-key.

This module holds only the arithmetic and the period rule, so those are tested
without MySQL. The ledger itself (one conditional UPDATE per reservation) lives
in :mod:`app.backend.storage`.
"""

import os
from datetime import datetime
from typing import Any, Dict, Optional

# 10,000,000 tokens is a real trial of deepseek-v4.1-flash, not a sampler:
# a live chat turn measures ~4–9k tokens (the SDK prompt carries the agent's
# tool schemas and instructions), so this is on the order of a thousand
# substantive turns — enough to try every product capability before the
# allowance runs out and the user is pointed at bring-your-own-key. Operators
# can raise or lower it with TYPOMASTER_FREE_MONTHLY_TOKENS without a code
# change; existing monthly ledgers keep the grant they were created with.
DEFAULT_FREE_TOKENS = 10_000_000


def default_grant() -> int:
    """The monthly free allowance, from env or the built-in default."""
    raw = os.getenv("TYPOMASTER_FREE_MONTHLY_TOKENS")
    if raw is None or not raw.strip():
        return DEFAULT_FREE_TOKENS
    try:
        return max(0, int(raw.strip()))
    except ValueError:
        return DEFAULT_FREE_TOKENS


def quota_period(when: datetime) -> str:
    """The calendar month a usage falls in, e.g. ``2026-12``."""
    return when.strftime("%Y-%m")


def next_period(period: str) -> str:
    """The month after ``YYYY-MM`` (used to reason about rollover in logs)."""
    year, month = (int(part) for part in period.split("-", 1))
    year, month = (year + 1, 1) if month == 12 else (year, month + 1)
    return f"{year:04d}-{month:02d}"


def snapshot(*, granted: int, used: int) -> Dict[str, Any]:
    """The public shape of a user's allowance for this period.

    A served request may push ``used`` just past ``granted`` (the reservation
    only gates the *start* of a request); ``remaining`` still reads 0 rather
    than a negative number, so a UI never shows "-12 tokens left".
    """
    granted = max(0, int(granted or 0))
    used = max(0, int(used or 0))
    remaining = max(0, granted - used)
    percent = 100.0 if granted == 0 else min(100.0, round(used / granted * 100, 2))
    return {
        "granted": granted,
        "used": used,
        "remaining": remaining,
        "exhausted": remaining == 0,
        "percent_used": percent,
    }


def allows(snap: Dict[str, Any]) -> bool:
    """Whether a new platform request may start under this allowance."""
    return int(snap.get("remaining") or 0) > 0


# Where the product's own pages live. The refusal is the one place a user in
# the chat panel learns *how* to get more tokens, so it names the page and the
# three fields instead of saying "go configure something somewhere". The
# frontend uses the same path (``SETTINGS_PATH`` in AIChat) to render a
# one-click button next to the message.
SETTINGS_PATH = "/settings"


def refusal_message(snap: Dict[str, Any] | None) -> str:
    """A readable refusal that tells the user exactly what to do next."""
    usage = ""
    if snap:
        usage = (
            f"（本月赠送 {snap['granted']:,} tokens，已用 {snap['used']:,}）"
        )
    return (
        f"本月的免费平台额度已用完{usage}。有两个办法继续用：\n"
        f"① 现在就能用：打开「设置 → 模型」，把「API 地址」「模型名称」「API Key」"
        f"换成你自己的 OpenAI 兼容服务（例如 https://api.openai.com/v1 + 你的 Key），"
        f"保存后对话请求直连你的服务商，本平台不扣额度、不计费；\n"
        f"② 等下个月 1 号：免费额度自动恢复，无需任何操作。"
    )


# True when the text is the allowance refusal, so a UI can render the
# "configure your own key" action without string-matching prose elsewhere.
def is_quota_refusal(code: Optional[str], message: str) -> bool:
    """Whether a failure is the spent-allowance refusal (not a generic error)."""
    return code == "llm_quota" or "免费平台额度已用完" in (message or "")


def build_gate(credential: Any, storage: Any, user_id: Optional[str]) -> Optional["StorageQuota"]:
    """The allowance gate for this request, or ``None`` when none applies.

    Only a *platform-funded* request by a known user draws on the free
    allowance. A bring-your-own-key request pays the user's own provider, and
    an anonymous request has no account to bill — neither may touch the ledger.
    """
    if getattr(credential, "source", "") != "platform" or not user_id:
        return None
    return StorageQuota(storage, user_id)


class StorageQuota:
    """Adapter: this user's allowance, backed by :class:`MySQLStorage`.

    ``reserve()`` claims a single token atomically — that is the gate, not the
    billing: it answers "can this platform request start?" without guessing how
    many tokens the reply will take. ``settle(total)`` then records the real
    usage once the terminal usage event arrives.
    """

    def __init__(self, storage: Any, user_id: str, grant: Optional[int] = None):
        self._storage = storage
        self.user_id = user_id
        self._grant = default_grant() if grant is None else max(0, int(grant))

    def _period(self) -> str:
        return quota_period(datetime.now())

    def snapshot(self) -> Dict[str, Any]:
        row = self._storage.get_llm_quota(self.user_id, self._period(), self._grant)
        return snapshot(granted=row["granted"], used=row["used"])

    def reserve(self) -> bool:
        return bool(
            self._storage.reserve_llm_quota(self.user_id, self._period(), 1, self._grant)
        )

    def settle(self, total_tokens: int) -> Dict[str, Any]:
        period = self._period()
        # The single token claimed by reserve() is already counted.
        extra = max(0, int(total_tokens or 0) - 1)
        if extra:
            self._storage.add_llm_quota_usage(self.user_id, period, extra)
        row = self._storage.get_llm_quota(self.user_id, period, self._grant)
        return snapshot(granted=row["granted"], used=row["used"])


__all__ = [
    "DEFAULT_FREE_TOKENS",
    "allows",
    "default_grant",
    "next_period",
    "quota_period",
    "is_quota_refusal",
    "refusal_message",
    "SETTINGS_PATH",
    "snapshot",
    "build_gate",
    "StorageQuota",
]
