"""
LLM Client - OpenAI-compatible Responses API client

This module provides a minimal client used by agents to call OpenAI-compatible
Responses APIs (including self-hosted compatible gateways).

Priority: Environment Variables > Config File > Defaults
"""

import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Optional
from urllib.parse import urlparse

import requests

from .logger import get_logger

logger = get_logger(__name__)


def _project_llm_config(repo_root: Optional[Path] = None) -> Dict[str, Any]:
    """Read ``config.yml`` for the ``from_env`` fallback, shaped like ``from_config`` input.

    Search order mirrors the product runtime: the working directory first (so
    a service started inside its deployment dir picks up its own file), then
    the repository root this package lives in. A missing or broken file is
    not an error — ``from_config`` then falls back to environment variables.
    The return value is ``{"llm": {...}}`` (the whole-config shape), because
    ``from_config`` reads ``config["llm"]``. ``repo_root`` is injectable so a
    test can run without the checkout's own config.yml in reach.
    """
    root = Path(repo_root) if repo_root is not None else Path(__file__).resolve().parents[2]
    for path in (Path.cwd() / "config.yml", root / "config.yml"):
        try:
            if not path.is_file():
                continue
            import yaml

            data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        except Exception as exc:  # noqa: BLE001 - a bad file must not break startup
            logger.warning(f"Ignoring unreadable {path}: {exc}")
            continue
        section = data.get("llm") if isinstance(data, dict) else None
        if isinstance(section, dict):
            return {"llm": section}
    return {}


def _is_loopback(url: str) -> bool:
    """Whether ``url`` addresses this machine (and so only works if local)."""
    try:
        host = urlparse(url if "://" in url else "http://" + url).hostname or ""
    except ValueError:
        return False
    return host in {"localhost", "127.0.0.1", "::1"} or host.startswith("127.")


def _platform_llm_config_section() -> Dict[str, Any]:
    """The built-in platform gateway, for callers with no endpoint of their own.

    A deployment configures exactly one gateway: ``TYPOMASTER_PLATFORM_LLM_*``
    drives the product chat, and it is the same credential the CLI/tool layer
    should use. ``from_env`` used to read only ``OPENAI_*`` + ``config.yml``,
    so on the production box (2026-12-29) it resolved to
    ``https://api.openai.com`` with no key and reported "LLM is not configured"
    while the platform gateway was serving chat on the very same host. Map the
    platform variables onto the ``config.yml`` shape, in that shape's order of
    precedence: ``TYPOMASTER_PLATFORM_LLM_*`` first, then the ``ANTHROPIC_*`` /
    ``OPENAI_*`` fallbacks ``PlatformLLMConfig`` itself uses, then the shipped
    defaults. Keyless (no platform key anywhere) yields ``{}`` — the client
    then stays disabled, which is the honest answer.
    """
    api_key = (
        os.getenv("TYPOMASTER_PLATFORM_LLM_API_KEY", "").strip()
        or os.getenv("ANTHROPIC_AUTH_TOKEN", "").strip()
        or os.getenv("OPENAI_API_KEY", "").strip()
    )
    if not api_key:
        return {}
    from .llm_credentials import PlatformLLMConfig

    platform = PlatformLLMConfig.from_env()
    return {
        "llm": {
            "enabled": True,
            "base_url": platform.base_url,
            "api_key": api_key,
            "model": platform.model,
            "max_output_tokens": 300,
        }
    }


@dataclass
class LLMClientConfig:
    """LLM client configuration"""
    enabled: bool = False
    base_url: str = "https://api.openai.com"
    api_key: Optional[str] = None
    model: str = "gpt-5.4"
    timeout: float = 30.0
    max_output_tokens: int = 300


class OpenAICompatibleResponsesClient:
    """
    Small OpenAI-compatible client for the /v1/responses endpoint.
    """

    def __init__(self, config: LLMClientConfig):
        self.config = config

    @classmethod
    def from_env(cls) -> "OpenAICompatibleResponsesClient":
        """Build client configuration from the environment *and* config.yml.

        Environment variables still win (``from_config`` applies them over
        the file). The file fallback matters: ``config.yml`` documents itself
        as the place to put the endpoint/key, but CLI callers used to get
        ``from_config({})`` and reported "LLM is not configured" on a machine
        that was in fact configured (``llm-check``, 2026-12-28).

        With neither ``OPENAI_*`` nor ``config.yml``, the shipped platform
        gateway is the last resort (a production host configures only
        ``TYPOMASTER_PLATFORM_LLM_*``; see
        :func:`_platform_llm_config_section`). ``OPENAI_*`` variables would
        still override the mapped values, so an operator's explicit choice
        is never silently replaced.
        """
        section = _project_llm_config()
        if section:
            return cls.from_config(section)
        platform = _platform_llm_config_section()
        if not platform:
            return cls.from_config({})
        client = cls.from_config(platform)
        # A stale endpoint in the environment must not defeat the fallback:
        # ``typomaster.env`` ships ``OPENAI_BASE_URL=http://127.0.0.1:19080``
        # (plus an empty key) while no gateway runs on that port, so the
        # platform key went to a refused loopback address (production,
        # 2026-12-29: enabled=True but "Connection refused"). Two loopback
        # endpoints mean a local gateway is genuinely in use — keep it.
        env_base = os.environ.get("OPENAI_BASE_URL", "").strip()
        platform_base = platform["llm"]["base_url"]
        if env_base and _is_loopback(env_base) and not _is_loopback(platform_base):
            client.config.base_url = platform_base
        return client


    @classmethod
    def from_request_config(cls, request_config: Dict[str, Any]) -> "OpenAICompatibleResponsesClient":
        """Build a client from user-supplied, per-request settings.

        Request settings deliberately do not consult environment variables: a
        user-configured key must be the key used for that request. The caller
        should never persist or log the supplied dictionary.
        """
        values = request_config if isinstance(request_config, dict) else {}
        api_key = str(values.get("api_key") or "").strip()
        base_url = str(values.get("base_url") or "https://api.openai.com").strip()
        model = str(values.get("model") or "gpt-5.4").strip()
        try:
            timeout = max(1.0, min(float(values.get("timeout", 30)), 300.0))
        except (TypeError, ValueError):
            timeout = 30.0
        try:
            max_output_tokens = max(1, min(int(values.get("max_output_tokens", 300)), 10000))
        except (TypeError, ValueError):
            max_output_tokens = 300
        enabled = bool(values.get("enabled", bool(api_key))) and bool(api_key)
        return cls(LLMClientConfig(
            enabled=enabled,
            base_url=base_url,
            api_key=api_key,
            model=model,
            timeout=timeout,
            max_output_tokens=max_output_tokens,
        ))

    @classmethod
    def from_config(cls, config: Dict[str, Any]) -> "OpenAICompatibleResponsesClient":
        """
        Build client configuration with priority:
        1. Environment variables (highest priority)
        2. Config file values
        3. Default values (lowest priority)
        """
        # Start with config file values or defaults
        llm_config = config.get("llm", {})

        enabled = llm_config.get("enabled", False)
        base_url = llm_config.get("base_url", "https://api.openai.com")
        api_key = llm_config.get("api_key")
        model = llm_config.get("model", "gpt-5.4")
        timeout = float(llm_config.get("timeout", 30))
        max_output_tokens = int(llm_config.get("max_output_tokens", 300))

        # Environment variables override config file. Empty values do not:
        # ``typomaster.env`` ships ``OPENAI_API_KEY=`` (and an unreachable
        # ``OPENAI_BASE_URL=http://127.0.0.1:19080``) as leftovers, and taking
        # those verbatim blanked the platform key this call is meant to use
        # (production, 2026-12-29: "LLM client is not configured" on a host
        # that does have one).
        api_env = os.environ.get("OPENAI_API_KEY", "").strip()
        if api_env:
            api_key = api_env
            logger.debug("Using OPENAI_API_KEY from environment variable")

        base_env = os.environ.get("OPENAI_BASE_URL", "").strip()
        if base_env:
            base_url = base_env
            logger.debug("Using OPENAI_BASE_URL from environment variable")

        model_env = os.environ.get("OPENAI_MODEL", "").strip()
        if model_env:
            model = model_env
            logger.debug("Using OPENAI_MODEL from environment variable")

        if "OPENAI_TIMEOUT" in os.environ:
            try:
                timeout = float(os.environ["OPENAI_TIMEOUT"])
            except ValueError:
                logger.warning("Invalid OPENAI_TIMEOUT, using config/default value")

        if "OPENAI_MAX_OUTPUT_TOKENS" in os.environ:
            try:
                max_output_tokens = int(os.environ["OPENAI_MAX_OUTPUT_TOKENS"])
            except ValueError:
                logger.warning("Invalid OPENAI_MAX_OUTPUT_TOKENS, using config/default value")

        # LLM_ENABLED can force enable/disable
        if "LLM_ENABLED" in os.environ:
            enabled = os.environ["LLM_ENABLED"].strip().lower() in {"1", "true", "yes", "on"}
            logger.debug("Using LLM_ENABLED from environment variable")
        elif api_key:
            # If API key is present (from config or env), enable LLM
            enabled = True

        return cls(
            LLMClientConfig(
                enabled=enabled,
                base_url=base_url,
                api_key=api_key,
                model=model,
                timeout=timeout,
                max_output_tokens=max_output_tokens,
            )
        )

    @property
    def is_enabled(self) -> bool:
        """Whether this client can make authenticated calls."""
        return bool(
            self.config.enabled
            and self.config.api_key
            and self.config.base_url
            and self.config.model
        )

    def _chat_completions_url(self) -> str:
        base_url = self.config.base_url.rstrip("/")
        api_root = base_url if base_url.endswith("/v1") else f"{base_url}/v1"
        return f"{api_root}/chat/completions"

    def generate_text(
        self,
        system_prompt: str,
        user_prompt: str,
        temperature: Optional[float] = None,
        max_output_tokens: Optional[int] = None,
    ) -> Dict[str, Any]:
        """
        Generate text from an OpenAI-compatible Chat Completions endpoint.
        """
        if not self.is_enabled:
            return {
                "success": False,
                "error": "LLM client is not configured",
            }

        payload: Dict[str, Any] = {
            "model": self.config.model,
            "messages": [
                {
                    "role": "system",
                    "content": system_prompt,
                },
                {
                    "role": "user",
                    "content": user_prompt,
                },
            ],
            "max_tokens": max_output_tokens or self.config.max_output_tokens,
        }

        if temperature is not None:
            payload["temperature"] = temperature

        try:
            response = requests.post(
                self._chat_completions_url(),
                headers={
                    "Authorization": f"Bearer {self.config.api_key}",
                    "Content-Type": "application/json",
                },
                json=payload,
                timeout=self.config.timeout,
            )

            if not response.ok:
                return {
                    "success": False,
                    "error": f"HTTP {response.status_code}: {response.text[:500]}",
                    "status_code": response.status_code,
                }

            # Force UTF-8 encoding for proper handling of non-ASCII characters
            # Some APIs return text/event-stream without charset, causing
            # requests to default to ISO-8859-1 which breaks Chinese characters
            response.encoding = "utf-8"
            data = response.json()
            output_text = self.extract_output_text(data)
            if not output_text:
                # Point the operator at *why*: a reasoning model that ran out
                # of budget mid-thought is healthy, it just needs more room.
                finish_reason = ""
                choices = data.get("choices")
                if isinstance(choices, list) and choices and isinstance(choices[0], dict):
                    finish_reason = str(choices[0].get("finish_reason") or "")
                reason = ""
                if finish_reason == "length":
                    reason = (
                        "; the model hit the token budget before producing text "
                        f"(max_tokens={payload['max_tokens']}) — raise max_output_tokens"
                    )
                return {
                    "success": False,
                    "error": "No text output found in response" + reason,
                    "raw": data,
                    "finish_reason": finish_reason,
                }

            return {
                "success": True,
                "text": output_text,
                "raw": data,
            }

        except requests.RequestException as exc:
            return {
                "success": False,
                "error": f"Request failed: {exc}",
            }
        except ValueError as exc:
            return {
                "success": False,
                "error": f"Invalid JSON response: {exc}",
            }

    def health_check(self) -> Dict[str, Any]:
        """Simple connectivity + auth + model health check."""
        # Reasoning models (deepseek-v4.1-flash among them) spend the first
        # tokens on ``reasoning_content`` and only then write ``content``. At
        # the old 10-token budget they hit ``finish_reason=length`` before any
        # visible text existed, so a perfectly healthy endpoint reported "No
        # text output found in response". 128 leaves room for the reasoning.
        result = self.generate_text(
            system_prompt="You are a health check assistant.",
            user_prompt="Reply with exactly: OK",
            temperature=0.0,
            max_output_tokens=128,
        )

        if not result.get("success"):
            return result

        response_text = str(result.get("text", "")).strip()
        if not response_text.upper().startswith("OK"):
            return {
                "success": False,
                "error": f"Unexpected health check response: {response_text}",
            }

        return {
            "success": True,
            "model": self.config.model,
            "base_url": self.config.base_url,
            "response_text": response_text,
        }

    @staticmethod
    def extract_output_text(response_data: Dict[str, Any]) -> str:
        """Extract text across common OpenAI-compatible response formats."""
        output_text = response_data.get("output_text")
        if isinstance(output_text, str) and output_text.strip():
            return output_text.strip()

        texts = []
        for item in response_data.get("output", []):
            if not isinstance(item, dict):
                continue
            for content in item.get("content", []):
                if not isinstance(content, dict):
                    continue
                text = content.get("text")
                if isinstance(text, str) and text.strip():
                    texts.append(text.strip())

        if texts:
            return "\n".join(texts)

        # Fallback for chat-completions-compatible gateways.
        choices = response_data.get("choices", [])
        if isinstance(choices, list) and choices:
            first = choices[0]
            if isinstance(first, dict):
                message = first.get("message", {})
                if isinstance(message, dict):
                    content = message.get("content")
                    if isinstance(content, str) and content.strip():
                        return content.strip()

        return ""

    # =========================================================================
    # Phase 2 & 3 Extension Methods
    # =========================================================================

    async def translate(
        self,
        text: str,
        source_lang: str,
        target_lang: str
    ) -> str:
        """
        Translate text using LLM.

        Args:
            text: Text to translate
            source_lang: Source language code
            target_lang: Target language code

        Returns:
            Translated text
        """
        system_prompt = """You are a professional translator. Translate the given text while:
1. Preserving markdown formatting and code blocks
2. Not translating code, only natural language text
3. Maintaining the original structure and style"""

        user_prompt = f"""Translate the following text from {source_lang} to {target_lang}:

{text}

Translation:"""

        result = self.generate_text(
            system_prompt=system_prompt,
            user_prompt=user_prompt,
            temperature=0.3
        )

        if result.get("success"):
            return result.get("text", "").strip()
        return ""

    async def analyze_issue(
        self,
        title: str,
        body: str,
        labels: list
    ) -> dict:
        """
        Analyze a GitHub Issue using LLM.

        Args:
            title: Issue title
            body: Issue body
            labels: List of labels

        Returns:
            Analysis result dictionary
        """
        system_prompt = """You are a code contribution assistant. Analyze GitHub issues and provide structured assessments.
Respond with valid JSON only."""

        user_prompt = f"""Analyze the following GitHub Issue:

Title: {title}
Body: {body}
Labels: {', '.join(labels)}

Provide a JSON response with these fields:
- difficulty: one of [beginner, intermediate, advanced, expert]
- type: one of [bug, feature, documentation, other]
- skills_required: list of required skills
- estimated_hours: estimated hours to complete (number)
- description_summary: brief summary of the issue

JSON:"""

        result = self.generate_text(
            system_prompt=system_prompt,
            user_prompt=user_prompt,
            temperature=0.3,
            max_output_tokens=500
        )

        if not result.get("success"):
            return self._default_issue_analysis()

        content = result.get("text", "").strip()
        return self._parse_json_response(content, self._default_issue_analysis())

    def generate_issue_fix_plan(
        self,
        title: str,
        body: str,
        labels: list,
        repository_context: str,
    ) -> dict:
        """Generate a machine-readable, bounded Issue fix plan.

        The caller is responsible for validating paths and running only an
        allow-listed test command.  This method intentionally returns data,
        never executable instructions.
        """
        system_prompt = """You are a cautious open-source contributor. Return valid JSON only.
Create the smallest safe fix for the GitHub issue using only files shown in the repository context.
Do not invent files or claim tests passed. Each file entry must contain a relative path,
operation (modify or add), and complete UTF-8 file content. Never include secrets.
The tests_to_run entries must be simple commands from this allow-list only:
pytest, python -m pytest, npm test, npm run test, go test, cargo test.
JSON schema:
{"summary": string, "files": [{"path": string, "operation": "modify"|"add", "content": string}],
 "tests_to_run": [string], "risk": "low"|"medium"|"high", "confidence": number}"""
        user_prompt = f"""GitHub Issue
Title: {title}
Body: {body}
Labels: {', '.join(labels)}

Repository context:
{repository_context}

Return the smallest complete plan as JSON."""
        result = self.generate_text(
            system_prompt=system_prompt,
            user_prompt=user_prompt,
            temperature=0.1,
            max_output_tokens=min(self.config.max_output_tokens, 12000),
        )
        if not result.get("success"):
            return {"success": False, "error": "LLM fix planning failed"}
        try:
            import json
            text = str(result.get("text", "")).strip()
            if text.startswith("```"):
                text = text.split("\n", 1)[1].rsplit("```", 1)[0].strip()
            parsed = json.loads(text)
        except (ValueError, TypeError, IndexError):
            return {"success": False, "error": "LLM returned invalid fix plan"}
        if not isinstance(parsed, dict):
            return {"success": False, "error": "LLM returned invalid fix plan"}
        return {"success": True, "plan": parsed}

    def generate_goal_strategy(self, goal: str, limit: int = 5, min_stars: int = 0) -> dict:
        """Turn a natural-language goal into bounded GitHub search metadata.

        This method deliberately produces data only.  Search queries are later
        validated and used by ``GoalPlanner``; no model-provided command is
        accepted here.
        """
        system_prompt = """You are a GitHub research planner. Return valid JSON only.
Decompose the user's goal into up to 4 independent research subgoals for finding
repositories, open issues, and pull requests. Use concise GitHub search terms,
not URLs, shell commands, credentials, or executable instructions.
Schema:
{"summary": string, "subgoals": [{"name": string, "intent": "security"|"bug"|"contribution"|"general", "repository_queries": [string], "issue_queries": [string], "pr_queries": [string], "priority": number}], "keywords": [string], "constraints": [string], "steps": [string]}"""
        user_prompt = f"Goal: {goal}\nMaximum repositories: {limit}\nMinimum stars: {min_stars}\nReturn JSON only."
        result = self.generate_text(
            system_prompt=system_prompt,
            user_prompt=user_prompt,
            temperature=0.1,
            max_output_tokens=min(self.config.max_output_tokens, 4000),
        )
        if not result.get("success"):
            return {"success": False, "error": "LLM goal planning failed"}
        try:
            text = str(result.get("text", "")).strip()
            if text.startswith("```"):
                text = text.split("\n", 1)[1].rsplit("```", 1)[0].strip()
            parsed = json.loads(text)
        except (ValueError, TypeError, IndexError):
            return {"success": False, "error": "LLM returned invalid goal strategy"}
        if not isinstance(parsed, dict):
            return {"success": False, "error": "LLM returned invalid goal strategy"}
        # A model must never be able to echo the credential supplied to this
        # request into a persisted/displayed planning result.
        secret = str(self.config.api_key or "")
        if secret:
            def redact(value):
                if isinstance(value, str):
                    return value.replace(secret, "[REDACTED]")
                if isinstance(value, list):
                    return [redact(item) for item in value]
                if isinstance(value, dict):
                    return {key: redact(item) for key, item in value.items()}
                return value
            parsed = redact(parsed)
        return {"success": True, "strategy": parsed}

    async def generate_strategy(
        self,
        repo_name: str,
        repo_description: str,
        issues_summary: list
    ) -> dict:
        """
        Generate contribution strategy using LLM.

        Args:
            repo_name: Repository name
            repo_description: Repository description
            issues_summary: List of issue summaries

        Returns:
            Strategy dictionary
        """
        system_prompt = """You are an open source contribution advisor. Help new contributors find the best way to start contributing.
Respond with valid JSON only."""

        issues_text = "\n".join([
            f"- #{i.get('number', 'N/A')}: {i.get('title', 'Unknown')} ({i.get('type', 'unknown')}, {i.get('difficulty', 'unknown')})"
            for i in issues_summary[:5]
        ])

        user_prompt = f"""Generate a contribution strategy for a new contributor:

Repository: {repo_name}
Description: {repo_description}

Available Issues:
{issues_text}

Provide a JSON response with:
- approach: overall approach description
- priority: one of [low, medium, high]
- steps: list of actionable steps

JSON:"""

        result = self.generate_text(
            system_prompt=system_prompt,
            user_prompt=user_prompt,
            temperature=0.4,
            max_output_tokens=500
        )

        if not result.get("success"):
            return self._default_strategy()

        content = result.get("text", "").strip()
        return self._parse_json_response(content, self._default_strategy())

    def _parse_json_response(self, content: str, default: dict) -> dict:
        """Parse JSON response with fallback to default."""
        import json
        import re

        try:
            # Try direct parsing
            return json.loads(content)
        except json.JSONDecodeError:
            pass

        # Try extracting from code block
        try:
            json_match = re.search(r'```(?:json)?\s*([\s\S]*?)```', content)
            if json_match:
                return json.loads(json_match.group(1))
        except json.JSONDecodeError:
            pass

        return default

    def _default_issue_analysis(self) -> dict:
        """Default issue analysis result."""
        return {
            "difficulty": "intermediate",
            "type": "other",
            "skills_required": [],
            "estimated_hours": 4,
            "description_summary": "Unable to analyze"
        }

    def _default_strategy(self) -> dict:
        """Default contribution strategy."""
        return {
            "approach": "Start with documentation issues to understand the project",
            "priority": "medium",
            "steps": [
                "Read CONTRIBUTING.md",
                "Find good first issues",
                "Comment to claim"
            ]
        }
