"""
LLM credential resolution: bring-your-own-key vs platform-provided.

Two very different callers share one agent loop:

* **BYOK** — the user pasted their own OpenAI-compatible endpoint + key. The
  key never leaves the request; the platform charges nothing.
* **Platform** — no user key. The backend's own gateway credential is used and
  the request is metered against that user's account.

The old code had neither: ``llm_config`` reached the *tool* layer through a
ContextVar, but the SDK conversation loop was always built from the server's
``ANTHROPIC_*`` environment, so a user's own endpoint never drove the chat, and
no usage was ever accounted. This module is the single decision point both
paths go through, so the invariant "a request uses exactly one credential, and
if it is ours, it is metered" holds in one place.
"""
from __future__ import annotations

import hashlib
import os
from dataclasses import dataclass, field
from typing import Any, Dict, Optional

from .logger import get_logger

logger = get_logger(__name__)

SOURCE_BYOK = "byok"
SOURCE_PLATFORM = "platform"
SOURCE_NONE = "none"


class LLMCredentialError(ValueError):
    """Raised when a request cannot be attributed to a usable credential."""


@dataclass
class LLMCredential:
    """The credential and endpoint one request will use."""

    source: str
    base_url: str = ""
    api_key: str = ""
    model: str = ""
    user_id: Optional[str] = None
    # Stable, non-reversible id for logs/metrics. Never the key itself.
    key_fingerprint: str = ""
    max_output_tokens: int = 300
    timeout: float = 30.0

    @property
    def is_byok(self) -> bool:
        return self.source == SOURCE_BYOK

    @property
    def is_platform(self) -> bool:
        return self.source == SOURCE_PLATFORM

    def __repr__(self) -> str:  # pragma: no cover - defensive: never leak the key
        return (
            f"LLMCredential(source={self.source!r}, base_url={self.base_url!r}, "
            f"model={self.model!r}, key_fingerprint={self.key_fingerprint!r})"
        )


def fingerprint(secret: str) -> str:
    """Short, non-reversible identifier safe to log and store."""
    if not secret:
        return ""
    return hashlib.sha256(secret.encode("utf-8")).hexdigest()[:16]


@dataclass
class PlatformLLMConfig:
    """The platform gateway credential (our key, not the user's)."""

    base_url: str = ""
    api_key: str = ""
    model: str = ""
    # Price book, consumed by the metering layer: USD per 1M input/output tokens.
    pricing: Dict[str, Dict[str, float]] = field(default_factory=dict)
    free_monthly_tokens: int = 0

    # Endpoint and model ship with the product: a user who never pastes a key
    # still gets a working chat. The key is a secret, so it is *only* read from
    # the environment — never written into this repo.
    DEFAULT_BASE_URL = "https://claude-api.myaigchub.cn/v1"
    DEFAULT_MODEL = "deepseek-v4.1-flash"

    @classmethod
    def from_env(cls) -> "PlatformLLMConfig":
        return cls(
            base_url=(
                os.getenv("TYPOMASTER_PLATFORM_LLM_BASE_URL", "").strip()
                or os.getenv("ANTHROPIC_BASE_URL", "").strip()
                or os.getenv("OPENAI_BASE_URL", "").strip()
                or cls.DEFAULT_BASE_URL
            ),
            api_key=(
                os.getenv("TYPOMASTER_PLATFORM_LLM_API_KEY", "").strip()
                or os.getenv("ANTHROPIC_AUTH_TOKEN", "").strip()
                or os.getenv("OPENAI_API_KEY", "").strip()
            ),
            model=(
                os.getenv("TYPOMASTER_PLATFORM_LLM_MODEL", "").strip()
                or os.getenv("ANTHROPIC_MODEL", "").strip()
                or os.getenv("OPENAI_MODEL", "").strip()
                or cls.DEFAULT_MODEL
            ),
            pricing=_parse_pricing(os.getenv("TYPOMASTER_PLATFORM_LLM_PRICING", "")),
            free_monthly_tokens=_int_env("TYPOMASTER_FREE_MONTHLY_TOKENS", 0),
        )

    @property
    def configured(self) -> bool:
        return bool(self.base_url and self.api_key and self.model)


def _parse_pricing(raw: str) -> Dict[str, Dict[str, float]]:
    """``model:in_per_million:out_per_million;model2:...`` → dict."""
    pricing: Dict[str, Dict[str, float]] = {}
    for chunk in (raw or "").split(";"):
        parts = chunk.split(":")
        if len(parts) != 3:
            continue
        model, price_in, price_out = (part.strip() for part in parts)
        if not model:
            continue
        try:
            pricing[model] = {
                "input_per_million": float(price_in),
                "output_per_million": float(price_out),
            }
        except ValueError:
            logger.warning("Ignoring malformed pricing entry: %s", model)
    return pricing


def _int_env(name: str, default: int) -> int:
    try:
        return max(0, int(os.getenv(name, str(default))))
    except ValueError:
        return default


def resolve(
    request_config: Optional[Dict[str, Any]],
    *,
    user_id: Optional[str] = None,
    platform: Optional[PlatformLLMConfig] = None,
    require_user: bool = True,
) -> LLMCredential:
    """Decide which credential one request uses.

    Priority:
      1. A complete user-supplied ``llm_config`` → BYOK (the user pays their
         own provider; the platform never sees the key).
      2. The platform gateway, but only for a logged-in user — platform tokens
         are billed to someone, and an anonymous caller has no account to bill.
      3. Nothing → :class:`LLMCredentialError` with an actionable message.

    An *incomplete* user config (e.g. key without base_url) is an error rather
    than a silent fallback: falling back would charge the platform for a
    request the user meant to pay for themselves.
    """
    platform = platform or PlatformLLMConfig.from_env()
    user_cfg = request_config if isinstance(request_config, dict) else None

    if user_cfg and (user_cfg.get("api_key") or "").strip():
        api_key = str(user_cfg["api_key"]).strip()
        base_url = str(user_cfg.get("base_url") or "").strip()
        model = str(user_cfg.get("model") or "").strip()
        missing = [name for name, value in (("base_url", base_url), ("model", model)) if not value]
        if missing:
            raise LLMCredentialError(
                "用户 LLM 配置不完整：缺少 "
                + "、".join(missing)
                + "。要么补全端点与模型，要么清空自定义密钥以使用平台额度。"
            )
        return LLMCredential(
            source=SOURCE_BYOK,
            base_url=base_url,
            api_key=api_key,
            model=model,
            user_id=user_id,
            key_fingerprint=fingerprint(api_key),
            max_output_tokens=_clamp_int(user_cfg.get("max_output_tokens"), 300, 1, 10000),
            timeout=_clamp_float(user_cfg.get("timeout"), 30.0, 1.0, 300.0),
        )

    if not require_user:
        # Internal callers (scheduled jobs, the CLI) may run platform-side.
        pass
    elif user_id is None:
        raise LLMCredentialError(
            "使用平台 AI 额度需要登录；或填入你自己的 API Key（只在该请求内使用，不计平台费用）。"
        )

    if platform.configured:
        return LLMCredential(
            source=SOURCE_PLATFORM,
            base_url=platform.base_url,
            api_key=platform.api_key,
            model=platform.model,
            user_id=user_id,
            key_fingerprint=fingerprint(platform.api_key),
            max_output_tokens=300,
            timeout=60.0,
        )

    raise LLMCredentialError("服务端未配置平台 LLM，且请求未提供用户 API Key。")


def _clamp_int(raw: Any, default: int, low: int, high: int) -> int:
    try:
        return max(low, min(int(raw), high))
    except (TypeError, ValueError):
        return default


def _clamp_float(raw: Any, default: float, low: float, high: float) -> float:
    try:
        return max(low, min(float(raw), high))
    except (TypeError, ValueError):
        return default


__all__ = [
    "LLMCredential",
    "LLMCredentialError",
    "PlatformLLMConfig",
    "fingerprint",
    "resolve",
    "SOURCE_BYOK",
    "SOURCE_PLATFORM",
    "SOURCE_NONE",
]
