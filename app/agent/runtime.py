"""
Typo Master Agent Runtime

Bridges product-facing backend APIs to TypoMasterAgent — the Claude Agent SDK
drives the conversation loop, while the deterministic typo workflow runs on
LangGraph state graphs (`src/agents/typo_workflow_graph.py`). Skills, workflows
and MCP servers are capabilities the agent calls as tools; `CoordinatorAgent`
remains only as a backwards-compatible alias.
"""

import asyncio
import contextvars
import json
import os
import re
import yaml
from pathlib import Path
from urllib import request as urlrequest
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional, Tuple

import pymysql
from pymysql.cursors import DictCursor

from src.agents.typo_master_agent import (
    AgentProviderConfig,
    TypoMasterAgent,
    TypoPipeline,
)
from src.agent_framework.agent_tools import build_handlers, wrap_as_sdk_tools
from src.agent_framework.logger import get_logger
from src.agent_framework.llm_client import OpenAICompatibleResponsesClient
from src.agent_framework.llm_credentials import (
    LLMCredential,
    LLMCredentialError,
    PlatformLLMConfig,
    fingerprint,
    resolve as resolve_llm_credential,
)
from src.agent_framework.permissions import (
    normalize_permissions,
    set_current_permissions,
    PERMISSION_GROUPS,
    get_current_permissions,
    is_permission_allowed,
    get_permission_denial_message,
)
from app.agent.registry import RuntimeRegistry

# Optional: LangChain MCP adapter (requires Python >= 3.10)
# Falls back to mock implementation on Python 3.9
try:
    from langchain_mcp_adapters.client import MultiServerMCPClient
    _MCP_AVAILABLE = True
except ImportError:
    _MCP_AVAILABLE = False
    MultiServerMCPClient = None  # type: ignore

logger = get_logger(__name__)

# Request-scoped settings for tools invoked by the Claude SDK.  The SDK owns
# the agent loop, so it cannot be given arbitrary Python arguments alongside a
# chat request; a ContextVar keeps credentials/config isolated per async task
# without putting secrets into the model's tool input.
_request_llm_config: contextvars.ContextVar[Optional[Dict[str, Any]]] = contextvars.ContextVar(
    "request_llm_config", default=None
)

# Per-request GitHub token of the logged-in user. Tools invoked inside the SDK
# loop resolve it so PR actions run as that user, not a shared server token.
_request_github_token: contextvars.ContextVar[Optional[str]] = contextvars.ContextVar(
    "request_github_token", default=None
)

# The credential resolved for the current request, so tools invoked inside the
# loop reuse the same endpoint/key instead of rebuilding from server config.
_request_llm_credential: contextvars.ContextVar[Optional[LLMCredential]] = (
    contextvars.ContextVar("request_llm_credential", default=None)
)

# The allowance gate this request was admitted under, plus the sink/user that
# bill it. Tools invoked inside the same loop (plan_github_goal,
# execute_skill → ask_ai, web3_autopilot, ...) call the platform model too; they
# must be gated and metered exactly like the chat that triggered them, or a
# user could keep spending free tokens through tools after the chat gate.
_request_quota_gate: contextvars.ContextVar[Optional[Any]] = contextvars.ContextVar(
    "request_quota_gate", default=None
)
_request_usage_sink: contextvars.ContextVar[
    Optional[Callable[[Dict[str, Any], LLMCredential, str], None]]
] = contextvars.ContextVar("request_usage_sink", default=None)
_request_llm_user_id: contextvars.ContextVar[Optional[str]] = contextvars.ContextVar(
    "request_llm_user_id", default=None
)

# The ledger a tool-invoked chat (execute_skill → ask_ai) must reserve against.
_request_quota_storage: contextvars.ContextVar[Optional[Any]] = contextvars.ContextVar(
    "request_quota_storage", default=None
)


def _meter_usage(
    credential: LLMCredential,
    usage_event: Dict[str, Any],
    usage_sink: Optional[Callable[[Dict[str, Any], "LLMCredential", str], None]],
    conversation_id: str,
) -> Optional[Dict[str, Any]]:
    """Turn a ``usage`` event into a billable record when the platform paid.

    BYOK requests are never metered: the user paid their own provider and the
    platform has no standing to charge for them. Platform requests are priced
    from the configured price book (absent prices fall back to the SDK's own
    ``total_cost_usd``), and handed to ``usage_sink`` exactly once.
    """
    if not credential.is_platform:
        return {"billing": {"source": credential.source, "metered": False}}

    platform = PlatformLLMConfig.from_env()
    input_tokens = int(usage_event.get("input_tokens") or 0)
    output_tokens = int(usage_event.get("output_tokens") or 0)
    price = platform.pricing.get(credential.model)
    amount_usd: Optional[float] = None
    if price:
        amount_usd = round(
            input_tokens / 1_000_000 * price.get("input_per_million", 0.0)
            + output_tokens / 1_000_000 * price.get("output_per_million", 0.0),
            8,
        )
    elif isinstance(usage_event.get("total_cost_usd"), (int, float)):
        amount_usd = float(usage_event["total_cost_usd"])

    record = {
        "user_id": credential.user_id,
        "model": credential.model,
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "total_tokens": input_tokens + output_tokens,
        "amount_usd": amount_usd,
        "conversation_id": conversation_id,
        "key_fingerprint": credential.key_fingerprint,
        "platform_funded": True,
    }
    logger.info(
        "platform LLM usage model=%s tokens_in=%s tokens_out=%s amount_usd=%s conversation=%s",
        credential.model,
        input_tokens,
        output_tokens,
        amount_usd,
        conversation_id or "-",
    )
    if usage_sink is not None:
        try:
            usage_sink(record, credential, conversation_id)
        except Exception:  # pragma: no cover - metering must not break chat
            logger.exception("usage_sink failed; chat continues unbilled")
    return {"billing": {"source": credential.source, "metered": True, "record": record}}


def _settle_quota(quota_gate: Any, usage_event: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Settle the allowance to the request's real token total. Never raises:
    a ledger hiccup must not break a reply the user already received."""
    try:
        total = int(usage_event.get("input_tokens") or 0) + int(
            usage_event.get("output_tokens") or 0
        )
        return quota_gate.settle(total)
    except Exception:  # pragma: no cover - metering is best effort
        logger.exception("llm quota settle failed; reply already served")
        return None


def _platform_credential_for_tools() -> Optional[LLMCredential]:
    """The platform credential for a model call made by a *tool*.

    Tools normally inherit the chat's own credential from the ContextVar, so a
    BYOK request's tools also spend the user's own key. A tool invoked outside
    any chat (a skill started straight from the REST API, a background job) has
    no inherited credential: it then runs on the platform gateway and must be
    gated and metered by its own caller.
    """
    inherited = _request_llm_credential.get()
    if inherited is not None:
        return inherited
    platform = PlatformLLMConfig.from_env()
    if not platform.configured:
        return None
    return LLMCredential(
        source="platform",
        base_url=platform.base_url,
        api_key=platform.api_key,
        model=platform.model,
        user_id=_request_llm_user_id.get(),
        key_fingerprint=fingerprint(platform.api_key),
    )


def _llm_client_for_request(effective_config: Optional[Dict[str, Any]] = None):
    """A legacy OpenAI-compatible client bound to this request's credential.

    ``runtime.plan_github_goal``, the LLM skills and the plan/PR writers use the
    one-shot ``OpenAICompatibleResponsesClient`` rather than the SDK loop; it
    used to be built from *server* config, so a user's own key never drove it.
    Build it per request from the credential the chat already resolved.
    """
    inherited = _request_llm_credential.get()

    def from_credential(cred: Optional[LLMCredential]):
        if cred is None:
            return None
        return OpenAICompatibleResponsesClient.from_request_config(
            {"api_key": cred.api_key, "base_url": cred.base_url, "model": cred.model}
        )

    if inherited is not None:
        return from_credential(inherited)
    if isinstance(effective_config, dict) and (effective_config.get("api_key") or "").strip():
        return OpenAICompatibleResponsesClient.from_request_config(effective_config)
    return from_credential(_platform_credential_for_tools())


@dataclass
class _ToolLLMGate:
    """Admission + settlement for one tool-initiated platform model call.

    A tool call has no streaming usage event: it is either refused up front
    (allowance gone → the tool returns the readable refusal instead of calling
    the provider) or served and then settled at its real token total. The total
    is taken from the client's own response where available, else from a rough
    prompt estimate.
    """

    quota_gate: Any
    usage_sink: Optional[Callable[[Dict[str, Any], LLMCredential, str], None]]
    credential: Optional[LLMCredential]
    conversation_id: str = ""
    honest_settled: bool = False

    def open(self) -> Optional[Dict[str, Any]]:
        """Reserve the first token; ``None`` means the allowance is gone."""
        if self.quota_gate is None:
            return None
        try:
            if self.quota_gate.reserve():
                return None
        except Exception:  # pragma: no cover - never fail open on ledger errors
            logger.exception("llm quota reserve failed; refusing the tool call")
        try:
            snap = self.quota_gate.snapshot()
        except Exception:  # pragma: no cover
            snap = None
        from app.backend.llm_quota import refusal_message, SETTINGS_PATH

        return {
            "implied": refusal_message(snap),
            "quota": snap,
            "next_step": {
                "action": "configure_own_key",
                "path": SETTINGS_PATH,
                "fields": ["API 地址", "模型名称", "API Key"],
            },
        }

    def settle(self, *, prompt_tokens: int, output_text: str = "", usage: Dict[str, Any] | None = None) -> None:
        """Settle the served call. ``usage`` (if present) wins over estimates."""
        if self.usage_sink is not None and self.credential is not None:
            try:
                event: Dict[str, Any] = {"input_tokens": 0, "output_tokens": 0}
                if isinstance(usage, dict):
                    event.update({
                        "input_tokens": int(usage.get("prompt_tokens") or 0),
                        "output_tokens": int(usage.get("completion_tokens") or 0),
                    })
                    self.honest_settled = bool(event["input_tokens"] or event["output_tokens"])
                if not self.honest_settled:
                    event["input_tokens"] = max(1, int(prompt_tokens))
                    event["output_tokens"] = max(1, len(output_text) // 4)
                _meter_usage(self.credential, event, self.usage_sink, self.conversation_id)
            except Exception:  # pragma: no cover - metering must not break a tool
                logger.exception("tool usage metering failed")
        if self.quota_gate is not None:
            extra = 0
            if isinstance(usage, dict):
                extra = int(usage.get("total_tokens") or 0)
            if not extra:
                extra = max(1, int(prompt_tokens)) + max(1, len(output_text) // 4)
            _settle_quota(self.quota_gate, {"input_tokens": extra - 1, "output_tokens": 0})


def _load_config() -> Dict[str, Any]:
    """Load configuration from config.yml with fallback to empty dict."""
    return _load_config_with_path()[0]


def _load_config_with_path() -> Tuple[Dict[str, Any], Optional[Path]]:
    """Load configuration from config.yml and return config plus path."""
    # Try multiple strategies to find config file
    script_dir = Path(__file__).parent.parent.parent
    cwd = Path.cwd()

    config_paths = [
        cwd / "config.yml",
        script_dir / "config.yml",
        Path("/Users/cc11001100/github/typo-master/typo-master/config.yml"),
    ]

    for config_path in config_paths:
        if config_path.exists():
            try:
                with open(config_path, "r", encoding="utf-8") as f:
                    config = yaml.safe_load(f)
                    if config:
                        logger.info(f"Loaded configuration from {config_path}")
                        return config, config_path
            except Exception as e:
                logger.warning(f"Failed to load config from {config_path}: {e}")

    logger.warning("No config file found, using environment variables only")
    return {}, None


@dataclass
class WorkflowRunRequest:
    workflow: str
    create_pr: bool
    owner: Optional[str] = None
    repo: Optional[str] = None
    days: int = 30
    min_stars: int = 100
    limit: int = 5
    github_token: Optional[str] = None
    work_item_type: Optional[str] = None
    work_item_number: Optional[int] = None
    action: str = "analyze"
    llm_config: Optional[Dict[str, Any]] = None


class TypeAgentRuntime:
    """
    Runtime façade for the product backend.
    """

    def __init__(self):
        self._agent: Optional[TypoMasterAgent] = None
        self._config_file: Optional[Path] = None
        # Load config and initialize LLM client with config file support
        logger.info(f"Initializing TypeAgentRuntime from cwd: {os.getcwd()}")
        self._config, self._config_file = _load_config_with_path()
        permissions = self._config.get("permissions") if isinstance(self._config, dict) else None
        set_current_permissions(normalize_permissions(permissions))
        logger.info(f"Config loaded, has llm section: {'llm' in self._config}")
        self._llm_client = OpenAICompatibleResponsesClient.from_config(self._config)
        if self._llm_client.is_enabled:
            logger.info(f"LLM client initialized with model: {self._llm_client.config.model}")
        else:
            logger.warning("LLM client not enabled - chat will use fallback responses")
        self._lock = asyncio.Lock()
        self._workflow_lock = asyncio.Lock()
        self._registry_lock = asyncio.Lock()
        self._registry = RuntimeRegistry()

        # TypoMasterAgent owns the agentic loop. The provider switch only
        # decides whether chat is SDK-driven (agentic) or one-shot LLM
        # (legacy); workflows always run through the agent's pipeline.
        self._provider_config = AgentProviderConfig.from_config(self._config)
        logger.info(f"TypoMasterAgent loop: {self._provider_config.provider}")

    async def initialize(self) -> None:
        async with self._lock:
            if self._agent is not None:
                return

            self._agent = TypoMasterAgent(
                github_token=os.getenv("GITHUB_TOKEN"),
                work_dir=os.getenv("AGENT_WORK_DIR", "./work"),
                llm_client=self._llm_client,
                provider_config=self._provider_config,
            )
            # The agent gets this runtime as its tool façade; no import cycle
            # because the agent module never imports app.agent.runtime.
            self._agent.set_tool_runtime(self)
            await self._agent.initialize()
            self._registry.ensure_builtin_skills()
            self._registry.save()
            logger.info("TypeAgentRuntime initialized with TypoMasterAgent")

    async def shutdown(self) -> None:
        async with self._lock:
            if self._agent is None:
                return
            await self._agent.stop()
            self._agent = None
            logger.info("TypeAgentRuntime shutdown complete")

    async def get_capabilities(self) -> Dict[str, Any]:
        if not self._agent:
            return {"success": False, "error": "Agent runtime is not initialized"}
        caps = self._agent.get_capabilities()
        if not isinstance(caps, dict):
            return {"success": False, "error": "invalid capabilities payload"}

        skills = self._registry.list_skills()
        mcp_servers = self._registry.list_mcp_servers()
        caps["skill_registry"] = {
            "total": len(skills),
            "enabled": len([item for item in skills if item.get("enabled", True)]),
            "builtin": len([item for item in skills if item.get("source") == "builtin"]),
            "custom": len([item for item in skills if item.get("source") != "builtin"]),
        }
        caps["mcp"] = {
            "enabled_servers": len([item for item in mcp_servers if item.get("enabled", True)]),
            "total_servers": len(mcp_servers),
            "adapter": "langchain-mcp-adapters",
        }
        features = caps.get("features")
        if isinstance(features, dict):
            features["mcp_tool_execution"] = True
            features["sql_execution"] = True
            features["goal_planning"] = True
        return caps

    async def run_workflow(self, req: WorkflowRunRequest) -> Dict[str, Any]:
        if not self._agent:
            return {"success": False, "error": "Agent runtime is not initialized"}

        if req.work_item_type in {"issue", "pull_request"}:
            if not req.owner or not req.repo or not req.work_item_number:
                return {"success": False, "error": "owner, repo, and work item number are required"}
            from src.web3_typo_hunter.core import GitHubClient
            from src.web3_typo_hunter.core.goal_executor import GoalWorkItemExecutor

            # This dedicated path is deliberately separate from the typo
            # coordinator workflow, so an Issue/PR can never trigger a repo scan.
            github = GitHubClient(token=req.github_token or os.getenv("GITHUB_TOKEN"))
            llm_client = (
                OpenAICompatibleResponsesClient.from_request_config(req.llm_config)
                if isinstance(req.llm_config, dict) else self._llm_client
            )
            async with self._workflow_lock:
                return await GoalWorkItemExecutor(github, llm_client).execute(
                    owner=req.owner,
                    repo=req.repo,
                    work_item_type=req.work_item_type,
                    work_item_number=req.work_item_number,
                    action=req.action,
                    create_pr=req.create_pr,
                )

        task: Dict[str, Any] = {
            "type": "run_workflow",
            "workflow": req.workflow,
            "create_pr": req.create_pr,
            "days": req.days,
            "min_stars": req.min_stars,
            "limit": req.limit,
            "owner": req.owner,
            "repo": req.repo,
        }
        # Preserve the established task shape unless a request supplied a
        # credential explicitly. The token is also applied to the coordinator
        # for the duration of this request below.
        if req.github_token is not None:
            task["github_token"] = req.github_token
        async with self._workflow_lock:
            request_token = req.github_token or os.getenv("GITHUB_TOKEN")
            agent_token = getattr(self._agent, "github_token", None)
            can_swap_token = hasattr(self._agent.pipeline, "set_github_token")
            if can_swap_token:
                self._agent.pipeline.set_github_token(request_token)
            try:
                return await self._agent.process_task(task)
            finally:
                if can_swap_token:
                    self._agent.pipeline.set_github_token(agent_token)

    async def plan_github_goal(
        self, goal: str, limit: int = 5, min_stars: int = 0,
        github_token: Optional[str] = None,
        llm_config: Optional[Dict[str, Any]] = None,
        llm_user_id: Optional[str] = None,
        quota_storage: Optional[Any] = None,
    ) -> Dict[str, Any]:
        """Plan a goal across GitHub without mutating repositories."""
        # A skill launched from inside a chat inherits the chat's user/ledger
        # for this call; started straight from the REST API they are passed in.
        tokens: List[Any] = []
        if llm_user_id is not None:
            tokens.append(_request_llm_user_id.set(llm_user_id))
        if quota_storage is not None:
            tokens.append(_request_quota_storage.set(quota_storage))
        try:
            return await self._plan_github_goal_inner(
                goal, limit, min_stars, github_token, llm_config
            )
        finally:
            for token in reversed(tokens):
                token.var.reset(token)

    async def _plan_github_goal_inner(
        self, goal: str, limit: int, min_stars: int,
        github_token: Optional[str], llm_config: Optional[Dict[str, Any]],
    ) -> Dict[str, Any]:
        normalized_goal = (goal or "").strip()
        if not normalized_goal:
            return {"success": False, "mode": "goal_planning", "error": "goal is required"}
        if not is_permission_allowed("github_read", self._get_permissions_dict()):
            return {
                "success": False,
                "mode": "goal_planning",
                "error": get_permission_denial_message("github_read"),
            }

        from src.web3_typo_hunter.core import GoalPlanner, GitHubClient

        effective_llm_config = (
            llm_config if isinstance(llm_config, dict) else _request_llm_config.get()
        )
        # The planner calls the model before it searches GitHub. Under BYOK it
        # inherits the user's key from this request's chat; started straight
        # from the REST API it runs on the platform gateway and draws on the
        # caller's allowance, like any other platform-funded call.
        llm_client = _llm_client_for_request(effective_llm_config)
        tool_gate = self._tool_llm_gate(with_settler=True)
        refusal = tool_gate.open() if tool_gate is not None else None
        if refusal is not None:
            return {
                "success": False,
                "mode": "goal_planning",
                "code": "llm_quota",
                "error": refusal["implied"],
                "quota": refusal["quota"],
                "next_step": refusal["next_step"],
            }
        # The planner's prompt is built inside GoalPlanner; a rough estimate is
        # all the settlement needs when the provider reports no usage.
        planner = GoalPlanner(
            GitHubClient(token=github_token or os.getenv("GITHUB_TOKEN")),
            llm_client=llm_client,
        )
        try:
            result = await asyncio.to_thread(planner.plan, normalized_goal, limit, min_stars)
            if tool_gate is not None:
                tool_gate.settle(prompt_tokens=len(normalized_goal) // 4 + 700)
            return result
        except Exception as exc:
            logger.exception("Goal planning failed")
            return {"success": False, "mode": "goal_planning", "error": str(exc)}

    def _llm_client_for_this_request(self):
        """The legacy client bound to this request's credential (tools use it)."""
        return _llm_client_for_request(_request_llm_config.get())

    def _tool_llm_gate(self, with_settler: bool = False) -> Optional[_ToolLLMGate]:
        """Gate + settler for a model call this runtime makes outside chat.

        Inside a chat the request's own gate/sink are inherited through the
        ContextVars. A skill or goal-plan started straight from the REST API
        has neither, yet still spends the platform key (``plan_github_goal``
        built its client from server config), so one is built from the
        storage/user the caller supplied on the request.
        """
        credential = _platform_credential_for_tools()
        # ``with_settler`` marks a call this runtime performs itself and can
        # settle (plan_github_goal). A web3 skill hands its LLM client to the
        # orchestrator, which spends tokens this frame never sees; refusing a
        # spent allowance up front is all it can honestly do.
        if credential is None or not credential.is_platform:
            return None  # BYOK or no platform gateway: nothing to gate
        quota_gate = _request_quota_gate.get()
        sink = _request_usage_sink.get()
        if quota_gate is None:
            storage = _request_quota_storage.get()
            user_id = _request_llm_user_id.get()
            if storage is not None and user_id:
                from app.backend.llm_quota import StorageQuota

                quota_gate = StorageQuota(storage, user_id)
        if sink is None:
            storage = _request_quota_storage.get()
            if storage is not None and hasattr(storage, "record_llm_usage"):
                def sink(record, _credential, _conversation, _storage=storage):
                    try:
                        _storage.record_llm_usage(record)
                    except Exception:  # pragma: no cover - billing is best effort
                        logger.exception("failed to record platform LLM usage")
        return _ToolLLMGate(
            quota_gate=quota_gate,
            usage_sink=sink if with_settler else None,
            credential=credential,
        )

    async def list_skills(self) -> List[Dict[str, Any]]:
        return self._registry.list_skills()

    async def upsert_skill(self, skill_name: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        normalized_name = (skill_name or "").strip()
        if not normalized_name:
            return {"success": False, "error": "skill name is required"}
        try:
            async with self._registry_lock:
                record = self._registry.upsert_skill(normalized_name, payload)
                self._registry.save()
            return {"success": True, "skill": record}
        except Exception as exc:
            return {"success": False, "error": str(exc)}

    async def delete_skill(self, skill_name: str) -> Dict[str, Any]:
        normalized_name = (skill_name or "").strip()
        if not normalized_name:
            return {"success": False, "error": "skill name is required"}
        async with self._registry_lock:
            found = self._registry.get_skill(normalized_name)
            if not found:
                return {"success": False, "error": f"skill not found: {normalized_name}"}
            deleted = self._registry.delete_skill(normalized_name)
            if not deleted:
                return {"success": False, "error": "builtin skill cannot be deleted"}
            self._registry.save()
        return {"success": True, "skill_name": normalized_name}

    async def list_mcp_servers(self) -> Dict[str, Any]:
        servers = self._registry.list_mcp_servers()
        return {
            "success": True,
            "servers": servers,
            "adapter": {
                "name": "langchain-mcp-adapters",
                "available": True,
                "note": "MCP support enabled",
            },
        }

    async def list_mcp_catalog(self, query: str = "") -> Dict[str, Any]:
        items = self._registry.list_mcp_catalog(query=query)
        return {
            "success": True,
            "items": items,
            "query": query,
        }

    def get_permissions(self) -> Dict[str, Any]:
        return {
            "success": True,
            "permissions": normalize_permissions(
                self._config.get("permissions") if isinstance(self._config, dict) else None
            ),
            "groups": {key: list(value) for key, value in PERMISSION_GROUPS.items()},
        }

    def update_permissions(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        if not isinstance(payload, dict):
            return {"success": False, "error": "permissions payload must be an object"}
        normalized = normalize_permissions(payload)
        set_current_permissions(normalized)
        if not isinstance(self._config, dict):
            self._config = {}
        self._config["permissions"] = normalized
        if not self._config_file:
            return {"success": False, "error": "config file not found"}
        try:
            with open(self._config_file, "w", encoding="utf-8") as f:
                yaml.safe_dump(self._config, f, allow_unicode=True, sort_keys=False)
        except Exception as exc:
            return {"success": False, "error": str(exc)}
        return {
            "success": True,
            "permissions": normalized,
            "groups": {key: list(value) for key, value in PERMISSION_GROUPS.items()},
        }

    async def install_mcp_from_catalog(
        self, catalog_id: str, overrides: Optional[Dict[str, Any]] = None
    ) -> Dict[str, Any]:
        normalized_id = (catalog_id or "").strip()
        if not normalized_id:
            return {"success": False, "error": "catalog_id is required"}
        try:
            async with self._registry_lock:
                record = self._registry.install_mcp_from_catalog(normalized_id, overrides=overrides or {})
                self._registry.save()
            return {"success": True, "server": record}
        except Exception as exc:
            return {"success": False, "error": str(exc)}

    async def upsert_mcp_server(self, server_id: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        normalized_id = (server_id or "").strip()
        if not normalized_id:
            return {"success": False, "error": "server id is required"}
        try:
            async with self._registry_lock:
                record = self._registry.upsert_mcp_server(normalized_id, payload)
                self._registry.save()
            return {"success": True, "server": record}
        except Exception as exc:
            return {"success": False, "error": str(exc)}

    async def delete_mcp_server(self, server_id: str) -> Dict[str, Any]:
        normalized_id = (server_id or "").strip()
        if not normalized_id:
            return {"success": False, "error": "server id is required"}
        async with self._registry_lock:
            if not self._registry.get_mcp_server(normalized_id):
                return {"success": False, "error": f"mcp server not found: {normalized_id}"}
            self._registry.delete_mcp_server(normalized_id)
            self._registry.save()
        return {"success": True, "server_id": normalized_id}

    async def probe_mcp_server(self, server_id: str) -> Dict[str, Any]:
        normalized_id = (server_id or "").strip()
        if not normalized_id:
            return {"success": False, "error": "server id is required"}
        server = self._registry.get_mcp_server(normalized_id)
        if not server:
            return {"success": False, "error": f"mcp server not found: {normalized_id}"}
        return await self._list_mcp_tools(server)

    async def execute_mcp_tool(
        self, server_id: str, tool_name: str, arguments: Optional[Dict[str, Any]] = None
    ) -> Dict[str, Any]:
        normalized_id = (server_id or "").strip()
        normalized_tool = (tool_name or "").strip()
        if not normalized_id:
            return {"success": False, "mode": "mcp", "error": "server_id is required"}
        if not normalized_tool:
            return {"success": False, "mode": "mcp", "error": "tool_name is required"}
        permissions = get_current_permissions()
        if not is_permission_allowed("api_call", permissions):
            return {
                "success": False,
                "mode": "mcp",
                "error": get_permission_denial_message("api_call"),
            }

        server = self._registry.get_mcp_server(normalized_id)
        if not server:
            return {"success": False, "mode": "mcp", "error": f"mcp server not found: {normalized_id}"}
        if not server.get("enabled", True):
            return {"success": False, "mode": "mcp", "error": f"mcp server is disabled: {normalized_id}"}

        return await self._invoke_mcp_tool(server, normalized_tool, arguments or {})

    async def execute_sql(
        self,
        database: str,
        query: str,
        args: Optional[List[Any]] = None,
        read_only: bool = True,
        max_rows: int = 200,
    ) -> Dict[str, Any]:
        params = {
            "database": database,
            "query": query,
            "args": args or [],
            "read_only": read_only,
            "max_rows": max_rows,
        }
        permissions = get_current_permissions()
        if not is_permission_allowed("api_call", permissions):
            if not self._allow_local_mysql_sql_without_api_permission(params):
                return {
                    "success": False,
                    "mode": "sql",
                    "error": get_permission_denial_message("api_call"),
                }
        return await self._execute_sql_skill("run_sql", params)

    async def execute_skill(
        self,
        skill_name: str,
        params: Optional[Dict[str, Any]] = None,
        skill_definition: Optional[Dict[str, Any]] = None,
        conversation_id: str = "",
        llm_user_id: Optional[str] = None,
        quota_storage: Optional[Any] = None,
    ) -> Dict[str, Any]:
        normalized_name = (skill_name or "").strip()
        if not normalized_name:
            return {"success": False, "error": "skill_name is required"}

        normalized_params = params or {}
        registered_skill = self._registry.get_skill(normalized_name)
        effective_skill: Dict[str, Any] = {}
        if isinstance(registered_skill, dict):
            effective_skill.update(registered_skill)
        if isinstance(skill_definition, dict):
            effective_skill.update(skill_definition)
        if effective_skill and "name" not in effective_skill:
            effective_skill["name"] = normalized_name
        if effective_skill and not bool(effective_skill.get("enabled", True)):
            return {
                "success": False,
                "mode": "skill_disabled",
                "error": f"Skill is disabled: {normalized_name}",
            }

        # A skill started straight from the REST API runs outside any chat, so
        # the request's user/ledger travel as explicit arguments; inside a chat
        # they are inherited through the ContextVars below.
        skill_user = llm_user_id if llm_user_id is not None else _request_llm_user_id.get()
        skill_ledger = (
            quota_storage if quota_storage is not None else _request_quota_storage.get()
        )
        tokens: List[Any] = []
        if llm_user_id is not None:
            tokens.append(_request_llm_user_id.set(llm_user_id))
        if quota_storage is not None:
            tokens.append(_request_quota_storage.set(quota_storage))
        try:
            return await self._execute_skill_inner(
                normalized_name,
                effective_skill=effective_skill,
                normalized_params=normalized_params,
                conversation_id=conversation_id,
                skill_user=skill_user,
                skill_ledger=skill_ledger,
            )
        finally:
            for token in reversed(tokens):
                token.var.reset(token)

    async def _execute_skill_inner(
        self,
        normalized_name: str,
        *,
        effective_skill: Dict[str, Any],
        normalized_params: Dict[str, Any],
        conversation_id: str,
        skill_user: Optional[str],
        skill_ledger: Optional[Any],
    ) -> Dict[str, Any]:
        """The dispatch body of :meth:`execute_skill` (kept separate so the
        request's user/ledger stay set for every branch, early returns too)."""
        executor = effective_skill.get("executor")
        if isinstance(executor, dict):
            # A custom "llm" executor prompts the model: refuse a spent
            # allowance before the body runs rather than after it spent money.
            if str(executor.get("type", "")).strip().lower() in {"llm", "prompt"}:
                gate = self._tool_llm_gate(with_settler=True)
                refusal = gate.open() if gate is not None else None
                if refusal is not None:
                    return {
                        "success": False,
                        "mode": "custom_executor_llm",
                        "code": "llm_quota",
                        "error": refusal["implied"],
                        "quota": refusal["quota"],
                        "next_step": refusal["next_step"],
                    }
            custom_result = await self._execute_custom_executor(
                normalized_name,
                executor=executor,
                params=normalized_params,
                conversation_id=conversation_id,
            )
            if custom_result.get("success"):
                return custom_result
            return custom_result

        workflow_skills = {
            "scan_typo",
            "fix_typo",
            "create_pr",
            "batch_scan",
            "search_github_repos",
            "search_trending_repos",
            "open_auto_triage",
            "open_create_issue",
            "open_release_note_builder",
            "plan_github_goal",
        }
        web3_skills = {
            "web3_search_opportunities",
            "web3_analyze_project",
            "web3_find_typo_opportunities",
            "web3_contribute_and_pr",
            "web3_translate_pr",
            "web3_find_issues",
            "web3_create_issue",
            "web3_batch_farm",
            "web3_autopilot",
            "repo_memory_block",
            "repo_memory_unblock",
            "repo_memory_status",
            "pr_quality_check",
        }
        secret_skills = {"scan_security_secrets", "open_secret_guard"}
        insecure_pattern_skills = {"open_insecure_pattern_scan"}
        dependency_skills = {"scan_dependency_vulns", "open_dependency_audit"}
        sql_skills = {"run_sql", "query_sql"}
        llm_skills = {"ask_ai", "summarize_diff"}
        webhook_skills = {"webhook_notify"}

        try:
            if normalized_name == "plan_github_goal":
                arguments = {
                    "goal": str(normalized_params.get("goal", "")),
                    "limit": int(normalized_params.get("limit", 5)),
                    "min_stars": int(normalized_params.get("min_stars", 0)),
                }
                if isinstance(normalized_params.get("llm_config"), dict):
                    arguments["llm_config"] = normalized_params["llm_config"]
                return await self.plan_github_goal(
                    **arguments,
                )
            if normalized_name == "open_create_issue":
                # 这是「创建 issue」，不是「提 PR」：改走同一套 issue 文案入口，
                # 参数名与 web3_create_issue 保持一致（owner/repo/problem）。
                return await self._execute_web3_skill(
                    "web3_create_issue", dict(normalized_params)
                )
            if normalized_name in workflow_skills:
                return await self._execute_workflow_skill(normalized_name, normalized_params)
            if normalized_name in web3_skills:
                return await self._execute_web3_skill(normalized_name, normalized_params)
            if normalized_name in secret_skills:
                return await self._execute_security_pattern_skill(normalized_name, normalized_params, mode="secret")
            if normalized_name in insecure_pattern_skills:
                return await self._execute_security_pattern_skill(normalized_name, normalized_params, mode="insecure")
            if normalized_name in dependency_skills:
                return await self._execute_dependency_audit_skill(normalized_name, normalized_params)
            if normalized_name in sql_skills:
                permission_key = "api_call"
                if not is_permission_allowed(permission_key):
                    if not self._allow_local_mysql_sql_without_api_permission(normalized_params):
                        return {
                            "success": False,
                            "mode": "sql",
                            "error": get_permission_denial_message(permission_key),
                        }
                return await self._execute_sql_skill(normalized_name, normalized_params)
            if normalized_name in webhook_skills:
                permission_key = "api_call"
                if not is_permission_allowed(permission_key):
                    return {
                        "success": False,
                        "mode": "webhook",
                        "error": get_permission_denial_message(permission_key),
                    }
                return await self._execute_webhook_skill(normalized_name, normalized_params)
            if normalized_name in llm_skills:
                prompt = str(
                    normalized_params.get("question")
                    or normalized_params.get("prompt")
                    or normalized_params.get("diff")
                    or ""
                ).strip()
                if not prompt:
                    prompt = f"Execute skill {normalized_name} with params: {json.dumps(normalized_params, ensure_ascii=False)}"
                chat_result = await self.chat(
                    prompt, [], conversation_id=conversation_id,
                    llm_user_id=skill_user, quota_storage=skill_ledger,
                )
                if not chat_result.get("success"):
                    return chat_result
                return {
                    "success": True,
                    "mode": "llm_skill",
                    "message": "LLM skill executed",
                    "result": {
                        "reply": chat_result.get("reply", ""),
                        "model": chat_result.get("model"),
                        "mode": chat_result.get("mode"),
                    },
                }
            if normalized_name == "mcp_client":
                return await self._execute_mcp_client_skill(normalized_name, normalized_params)
        except Exception as exc:
            logger.exception("Skill execution failed: %s", normalized_name)
            return {"success": False, "error": str(exc), "mode": "error"}

        if effective_skill:
            return {
                "success": False,
                "mode": "unsupported",
                "error": f"Skill {normalized_name} is configured but has no supported executor",
            }

        # Final fallback for unrecognized skills: run through LLM instruction flow.
        fallback_prompt = (
            f"You are executing a custom skill named '{normalized_name}'.\n"
            f"Parameters: {json.dumps(normalized_params, ensure_ascii=False)}\n"
            "Return concise execution guidance and expected outputs."
        )
        fallback_result = await self.chat(
            fallback_prompt, [], conversation_id=conversation_id,
            llm_user_id=skill_user, quota_storage=skill_ledger,
        )
        if not fallback_result.get("success"):
            return {
                "success": False,
                "error": f"Unsupported skill: {normalized_name}",
                "mode": "unsupported",
            }
        return {
            "success": True,
            "mode": "custom_fallback",
            "message": f"Skill {normalized_name} executed via fallback",
            "result": {
                "reply": fallback_result.get("reply", ""),
                "model": fallback_result.get("model"),
            },
        }

    async def _execute_custom_executor(
        self,
        skill_name: str,
        executor: Dict[str, Any],
        params: Dict[str, Any],
        conversation_id: str = "",
    ) -> Dict[str, Any]:
        executor_type = str(executor.get("type", "")).strip().lower()
        if not executor_type:
            return {"success": False, "error": "executor.type is required", "mode": "custom_executor"}

        if executor_type in {"workflow", "run_workflow"}:
            workflow = str(executor.get("workflow", "single_project")).strip() or "single_project"
            owner_key = str(executor.get("ownerParam", "owner"))
            repo_key = str(executor.get("repoParam", "repo"))
            owner = params.get(owner_key) or params.get("owner")
            repo = params.get(repo_key) or params.get("repo")
            create_pr = bool(executor.get("create_pr", params.get("create_pr", False)))
            days = int(params.get("days", executor.get("days", 30)))
            min_stars = int(params.get("min_stars", executor.get("min_stars", 100)))
            limit = int(params.get("limit", executor.get("limit", 5)))

            if workflow == "single_project" and (not owner or not repo):
                return {
                    "success": False,
                    "mode": "custom_executor",
                    "error": "single_project workflow requires owner and repo params",
                }

            workflow_result = await self.run_workflow(
                WorkflowRunRequest(
                    workflow=workflow,
                    create_pr=create_pr,
                    owner=str(owner) if owner else None,
                    repo=str(repo) if repo else None,
                    days=days,
                    min_stars=min_stars,
                    limit=limit,
                )
            )
            return {
                "success": bool(workflow_result.get("success", False)),
                "mode": "custom_executor_workflow",
                "message": f"Custom workflow executor finished for {skill_name}",
                "result": workflow_result,
                "error": workflow_result.get("error"),
            }

        if executor_type in {"mcp", "mcp_tool"}:
            server_id = str(executor.get("server_id") or params.get("server_id") or "").strip()
            tool_name = str(
                executor.get("tool")
                or executor.get("tool_name")
                or params.get("tool")
                or params.get("tool_name")
                or ""
            ).strip()
            arguments = params.get("arguments")
            if not isinstance(arguments, dict):
                arguments = {
                    key: value
                    for key, value in params.items()
                    if key not in {"server_id", "tool", "tool_name", "arguments"}
                }
            mcp_result = await self.execute_mcp_tool(server_id, tool_name, arguments)
            return {
                "success": bool(mcp_result.get("success", False)),
                "mode": "custom_executor_mcp",
                "message": f"Custom MCP executor finished for {skill_name}",
                "result": mcp_result.get("result"),
                "error": mcp_result.get("error"),
            }

        if executor_type in {"sql", "database"}:
            permission_key = "api_call"
            merged_params = {**params}
            for key in ("host", "port", "user", "password", "database", "query", "read_only", "max_rows"):
                if key in executor and key not in merged_params:
                    merged_params[key] = executor.get(key)
            if not is_permission_allowed(permission_key):
                if not self._allow_local_mysql_sql_without_api_permission(merged_params):
                    return {
                        "success": False,
                        "mode": "custom_executor_sql",
                        "error": get_permission_denial_message(permission_key),
                    }
            sql_result = await self._execute_sql_skill(skill_name, merged_params)
            return {
                "success": bool(sql_result.get("success", False)),
                "mode": "custom_executor_sql",
                "message": f"Custom SQL executor finished for {skill_name}",
                "result": sql_result.get("result"),
                "error": sql_result.get("error"),
            }

        if executor_type in {"http", "webhook"}:
            permission_key = "api_call"
            if not is_permission_allowed(permission_key):
                return {
                    "success": False,
                    "mode": "custom_executor",
                    "error": get_permission_denial_message(permission_key),
                }
            url = str(executor.get("url") or params.get("url") or "").strip()
            if not url:
                return {"success": False, "mode": "custom_executor", "error": "executor.url is required for http executor"}
            method = str(executor.get("method", "POST")).upper()
            payload = params.get("payload", params)
            return await self._execute_webhook_skill(
                skill_name,
                {"url": url, "method": method, "payload": payload},
            )

        if executor_type in {"llm", "prompt"}:
            permission_key = "llm_request"
            if not is_permission_allowed(permission_key):
                return {
                    "success": False,
                    "mode": "custom_executor_llm",
                    "error": get_permission_denial_message(permission_key),
                }
            template = str(executor.get("prompt") or executor.get("template") or "").strip()
            prompt = template or f"Execute custom skill {skill_name} with params {json.dumps(params, ensure_ascii=False)}"
            chat_result = await self.chat(
                prompt, [], conversation_id=conversation_id,
                llm_user_id=_request_llm_user_id.get(),
                quota_storage=_request_quota_storage.get(),
            )
            if not chat_result.get("success"):
                return chat_result
            return {
                "success": True,
                "mode": "custom_executor_llm",
                "message": f"Custom LLM executor finished for {skill_name}",
                "result": {
                    "reply": chat_result.get("reply", ""),
                    "model": chat_result.get("model"),
                    "mode": chat_result.get("mode"),
                },
            }

        return {"success": False, "mode": "custom_executor", "error": f"Unsupported executor type: {executor_type}"}

    async def _execute_workflow_skill(self, skill_name: str, params: Dict[str, Any]) -> Dict[str, Any]:
        # Every branch below either drafts PR copy with the model (discovery /
        # PR writer) or runs a typo workflow whose PR copy does: a spent
        # allowance must refuse before a repo is cloned or a token is spent.
        workflow_gate = self._tool_llm_gate(with_settler=False)
        workflow_refusal = workflow_gate.open() if workflow_gate is not None else None
        if workflow_refusal is not None:
            return {
                "success": False,
                "mode": "workflow_skill",
                "code": "llm_quota",
                "error": workflow_refusal["implied"],
                "quota": workflow_refusal["quota"],
                "next_step": workflow_refusal["next_step"],
            }
        owner, repo = self._extract_owner_repo(params)
        days = int(params.get("days", 30))
        min_stars = int(params.get("minStars", params.get("min_stars", 100)))
        limit = int(params.get("limit", 5))

        if skill_name in {"search_github_repos", "search_trending_repos"}:
            workflow_result = await self.run_workflow(
                WorkflowRunRequest(
                    workflow="batch_projects",
                    create_pr=False,
                    days=days,
                    min_stars=min_stars,
                    limit=limit,
                )
            )
            return {
                "success": bool(workflow_result.get("success", False)),
                "mode": "workflow_skill",
                "message": f"{skill_name} executed via batch workflow",
                "result": workflow_result,
                "error": workflow_result.get("error"),
            }

        if skill_name in {"batch_scan"}:
            workflow_result = await self.run_workflow(
                WorkflowRunRequest(
                    workflow="batch_projects",
                    create_pr=bool(params.get("create_pr", False)),
                    days=days,
                    min_stars=min_stars,
                    limit=limit,
                )
            )
            return {
                "success": bool(workflow_result.get("success", False)),
                "mode": "workflow_skill",
                "message": "batch_scan executed",
                "result": workflow_result,
                "error": workflow_result.get("error"),
            }

        if not owner or not repo:
            return {
                "success": False,
                "mode": "workflow_skill",
                "error": "owner/repo are required. You can pass {\"owner\":\"...\",\"repo\":\"...\"} or {\"repository\":\"owner/repo\"}.",
            }

        create_pr = skill_name == "create_pr" or bool(params.get("create_pr", False))
        workflow_result = await self.run_workflow(
            WorkflowRunRequest(
                workflow="single_project",
                create_pr=create_pr,
                owner=owner,
                repo=repo,
                days=days,
                min_stars=min_stars,
                limit=limit,
            )
        )
        return {
            "success": bool(workflow_result.get("success", False)),
            "mode": "workflow_skill",
            "message": f"{skill_name} executed on {owner}/{repo}",
            "result": workflow_result,
            "error": workflow_result.get("error"),
        }

    async def _execute_web3_skill(self, skill_name: str, params: Dict[str, Any]) -> Dict[str, Any]:
        """Execute Web3 蹭 PR skills, all backed by the shared core 底座."""
        from src.web3_typo_hunter.core import ContributionOrchestrator, GitHubClient
        from src.web3_typo_hunter.core.github_client import resolve_github_token
        from src.web3_typo_hunter.core.pr_writer import IssueContentWriter

        if skill_name == "web3_autopilot":
            # 优先用调用方（已登录用户）传入的 token，其次才回退到本机配置。
            autopilot_token = str(params.get("github_token") or "").strip() or resolve_github_token(None)
            if not autopilot_token:
                return {"success": False, "mode": "web3_skill", "error": "missing github token"}
            orch = ContributionOrchestrator(github_client=GitHubClient(token=autopilot_token))
            res = await asyncio.get_event_loop().run_in_executor(
                None,
                lambda: orch.run_autopilot(
                    days=int(params.get("days", 30)),
                    min_stars=int(params.get("min_stars", 50)),
                    search_limit=int(params.get("search_limit", params.get("limit", 10))),
                    max_prs=int(params.get("max_prs", 1)),
                    create_pr=bool(params.get("create_pr", True)),
                    min_score=float(params.get("min_score", 0)),
                    topics=params.get("topics"),
                    query=params.get("query"),
                    languages=params.get("languages"),
                    kinds=params.get("kinds"),
                    llm_client=self._llm_client_for_this_request(),
                ),
            )
            return {
                "success": bool(res.get("success")),
                "mode": "web3_skill",
                "message": (
                    f"Autopilot created {res.get('prs_created', 0)} PR(s)"
                    if res.get("prs_created")
                    else f"Autopilot scanned {res.get('attempted', 0)} repo(s), no PR created"
                ),
                "result": res,
            }

        if skill_name == "pr_quality_check":
            from src.web3_typo_hunter.core.pr_quality import check_candidate

            verdict = check_candidate(
                kind=str(params.get("kind", "typo")),
                repo=str(params.get("repo", "")),
                path=str(params.get("path", "")),
                typos_fixed=int(params.get("typos_fixed", 0) or 0),
                files_changed=int(params.get("files_changed", 1) or 1),
                stars=params.get("stars"),
                title=str(params.get("title", "")),
                body=str(params.get("body", "")),
                repo_gate=True,
            )
            return {"success": True, "mode": "web3_skill", "result": verdict.as_dict()}

        if skill_name.startswith("repo_memory_"):
            from src.web3_typo_hunter.core.repo_blocklist import (
                block, list_blocks, unblock,
            )
            from src.web3_typo_hunter.core.repo_progress import repo_progress

            if skill_name == "repo_memory_block":
                try:
                    entry = block(
                        str(params.get("target", "")),
                        reason=params.get("reason"),
                        days=params.get("days"),
                    )
                except ValueError as exc:
                    return {"success": False, "mode": "web3_skill", "error": str(exc)}
                return {"success": True, "mode": "web3_skill", "result": {"blocked": entry}}
            if skill_name == "repo_memory_unblock":
                removed = unblock(str(params.get("target", "")))
                return {"success": True, "mode": "web3_skill", "result": {"removed": removed}}
            # repo_memory_status
            owner, repo_name = params.get("owner"), params.get("repo")
            payload: Dict[str, Any] = {"blocklist": list_blocks()}
            if owner and repo_name:
                payload["progress"] = repo_progress(f"{owner}/{repo_name}")
            return {"success": True, "mode": "web3_skill", "result": payload}

        # 已登录用户传入的 token 优先；没有才回退到服务器配置。
        github_token = str(params.get("github_token") or "").strip() or resolve_github_token(os.getenv("GITHUB_TOKEN"))
        # The PR writer calls the model to draft copy; a spent allowance must
        # refuse before a repo is cloned or a token is spent. The write itself
        # is settled by the orchestrator's own usage records where available.
        web3_gate = self._tool_llm_gate(with_settler=True)
        web3_refusal = web3_gate.open() if web3_gate is not None else None
        if web3_refusal is not None:
            return {
                "success": False,
                "mode": "web3_skill",
                "code": "llm_quota",
                "error": web3_refusal["implied"],
                "quota": web3_refusal["quota"],
                "next_step": web3_refusal["next_step"],
            }
        client = GitHubClient(token=github_token)
        orch = ContributionOrchestrator(github_client=client)

        try:
            if skill_name == "web3_search_opportunities":
                # 按易蹭度搜索并排序目标仓库（替代旧的空投搜索）
                days = int(params.get("days", 30))
                min_stars = int(params.get("min_stars", 50))
                limit = int(params.get("limit", 10))
                from src.web3_typo_hunter.discovery.repo_finder import RepoFinder
                finder = RepoFinder(github_token)
                repos = finder.search_web3_repos(days=days, min_stars=min_stars, limit=limit)
                scored = orch.find_opportunities(repos, top_n=limit)
                return {
                    "success": True,
                    "mode": "web3_skill",
                    "message": f"Found {len(scored)} contribution-friendly repos",
                    "result": {"total": len(scored), "projects": scored},
                }

            if skill_name == "web3_analyze_project":
                owner, repo = self._extract_owner_repo(params)
                if not owner or not repo:
                    return {"success": False, "mode": "web3_skill", "error": "owner and repo are required"}
                cf = orch.scorer.score(owner, repo)
                info = client.get_repository(owner, repo) or {}
                return {
                    "success": True,
                    "mode": "web3_skill",
                    "message": f"Analyzed {owner}/{repo}",
                    "result": {
                        "name": info.get("name"),
                        "full_name": info.get("full_name"),
                        "url": info.get("html_url"),
                        "stars": info.get("stargazers_count"),
                        "forks": info.get("forks_count"),
                        **cf.as_dict(),
                    },
                }

            if skill_name == "web3_find_typo_opportunities":
                owner, repo = self._extract_owner_repo(params)
                if not owner or not repo:
                    return {"success": False, "mode": "web3_skill", "error": "owner and repo are required"}
                create_pr = bool(params.get("create_pr", False))
                res = await asyncio.get_event_loop().run_in_executor(
                    None,
                    lambda: orch.contribute_typo_pr(
                        owner, repo, create_pr=create_pr, llm_client=self._llm_client_for_this_request()
                    ),
                )
                return {
                    "success": res.get("success", False),
                    "mode": "web3_skill",
                    "message": f"Found {res.get('typos_found', 0)} typos in {owner}/{repo}",
                    "result": {"owner": owner, "repo": repo, **res},
                }

            if skill_name == "web3_contribute_and_pr":
                owner, repo = self._extract_owner_repo(params)
                if not owner or not repo:
                    return {"success": False, "mode": "web3_skill", "error": "owner and repo are required"}
                create_pr = bool(params.get("create_pr", True))
                res = await asyncio.get_event_loop().run_in_executor(
                    None,
                    lambda: orch.contribute_typo_pr(
                        owner, repo, create_pr=create_pr, llm_client=self._llm_client_for_this_request()
                    ),
                )
                return {
                    "success": res.get("success", False),
                    "mode": "web3_skill",
                    "message": f"PR created for {owner}/{repo}" if res.get("pr_created") else f"Typo scan done for {owner}/{repo}: {res.get('message', '')}",
                    "result": {"owner": owner, "repo": repo, **res},
                }

            if skill_name == "web3_translate_pr":
                owner, repo = self._extract_owner_repo(params)
                if not owner or not repo:
                    return {"success": False, "mode": "web3_skill", "error": "owner and repo are required"}
                target_lang = str(params.get("target_lang", "zh"))
                create_pr = bool(params.get("create_pr", True))
                res = await asyncio.get_event_loop().run_in_executor(
                    None,
                    lambda: orch.contribute_translation_pr(
                        owner, repo, target_lang=target_lang, create_pr=create_pr,
                        llm_client=self._llm_client_for_this_request(),
                    ),
                )
                return {
                    "success": res.get("success", False),
                    "mode": "web3_skill",
                    "message": f"Translation PR for {owner}/{repo}" if res.get("pr_created") else f"Translation done: {res.get('message', res.get('error', ''))}",
                    "result": {"owner": owner, "repo": repo, **res},
                }

            if skill_name == "web3_find_issues":
                owner, repo = self._extract_owner_repo(params)
                if not owner or not repo:
                    return {"success": False, "mode": "web3_skill", "error": "owner and repo are required"}
                labels = params.get("labels")
                limit = int(params.get("limit", 30))
                issues = await asyncio.get_event_loop().run_in_executor(
                    None, lambda: orch.discover_issues(owner, repo, labels=labels, limit=limit)
                )
                return {
                    "success": True,
                    "mode": "web3_skill",
                    "message": f"Found {len(issues)} contribution-friendly issues in {owner}/{repo}",
                    "result": {"owner": owner, "repo": repo, "issues": issues, "total": len(issues)},
                }

            if skill_name == "web3_create_issue":
                owner, repo = self._extract_owner_repo(params)
                if not owner or not repo:
                    return {"success": False, "mode": "web3_skill", "error": "owner and repo are required"}
                problem = str(params.get("problem") or "").strip()
                if not problem:
                    return {
                        "success": False,
                        "mode": "web3_skill",
                        "code": "missing_problem",
                        "error": "problem is required: describe what is wrong in the repository so the issue can be written for it",
                    }
                # issue 也是对外动作：拉黑与拒绝静默期对 PR 和 issue 一视同仁。
                from src.web3_typo_hunter.core.pr_memory import should_skip_repo

                skip_reason = should_skip_repo(f"{owner}/{repo}", create_pr=True)
                if skip_reason:
                    return {
                        "success": False,
                        "mode": "web3_skill",
                        "code": "repo_skipped",
                        "error": f"{owner}/{repo} is skipped: {skip_reason}",
                    }
                labels = params.get("labels")
                files = params.get("files")
                if isinstance(files, str):
                    files = [files]
                writer = IssueContentWriter(client, self._llm_client_for_this_request())
                content = await asyncio.get_event_loop().run_in_executor(
                    None,
                    lambda: writer.generate(
                        owner=owner,
                        repo=repo,
                        problem=problem,
                        evidence=params.get("evidence"),
                        files=files,
                        title_hint=params.get("title_hint") or params.get("title"),
                        labels=labels,
                    ),
                )
                created = await asyncio.get_event_loop().run_in_executor(
                    None,
                    lambda: client.create_issue(
                        owner, repo, title=content.title, body=content.body, labels=labels
                    ),
                )
                steps = ["generate_issue_copy", "create_issue"]
                if not created.get("success"):
                    return {
                        "success": False,
                        "mode": "web3_skill",
                        "error": f"Failed to create issue: {created.get('message') or 'unknown error'}",
                        "result": {
                            "owner": owner,
                            "repo": repo,
                            "title": content.title,
                            "body": content.body,
                            "language": content.language,
                            "generated_by": content.generated_by,
                            "steps_executed": steps,
                        },
                    }
                return {
                    "success": True,
                    "mode": "web3_skill",
                    "message": f"Issue #{created.get('number')} filed in {owner}/{repo}",
                    "result": {
                        "owner": owner,
                        "repo": repo,
                        "issue_number": created.get("number"),
                        "issue_url": created.get("html_url"),
                        "title": content.title,
                        "body": content.body,
                        "language": content.language,
                        "generated_by": content.generated_by,
                        "steps_executed": steps,
                    },
                }

            if skill_name == "web3_batch_farm":
                projects = params.get("projects", [])
                create_prs = bool(params.get("create_prs", True))
                if not projects or not isinstance(projects, list):
                    return {"success": False, "mode": "web3_skill", "error": "projects must be a list of {owner, repo} objects"}
                results = []
                for project in projects:
                    o = project.get("owner")
                    r = project.get("repo")
                    if o and r:
                        pr = await self._execute_web3_skill("web3_contribute_and_pr", {"owner": o, "repo": r, "create_pr": create_prs})
                        results.append({"owner": o, "repo": r, "result": pr})
                successful = sum(1 for r in results if r["result"].get("success"))
                return {
                    "success": successful > 0,
                    "mode": "web3_skill",
                    "message": f"Batch farm: {successful}/{len(projects)} successful",
                    "result": {"total": len(projects), "successful": successful, "failed": len(projects) - successful, "details": results},
                }

            return {
                "success": False,
                "mode": "web3_skill",
                "error": f"Unknown Web3 skill: {skill_name}",
            }

        except Exception as exc:
            logger.exception("Web3 skill execution failed: %s", skill_name)
            return {"success": False, "error": str(exc), "mode": "web3_skill"}

    @staticmethod
    def _extract_owner_repo(params: Dict[str, Any]) -> Tuple[Optional[str], Optional[str]]:
        owner = params.get("owner")
        repo = params.get("repo")
        if owner and repo:
            return str(owner), str(repo)

        for key in ("repository", "repoFullName", "target"):
            value = params.get(key)
            if isinstance(value, str) and "/" in value:
                maybe_owner, maybe_repo = value.split("/", 1)
                maybe_owner = maybe_owner.strip()
                maybe_repo = maybe_repo.strip()
                if maybe_owner and maybe_repo:
                    return maybe_owner, maybe_repo
        return None, None

    async def _execute_webhook_skill(self, skill_name: str, params: Dict[str, Any]) -> Dict[str, Any]:
        url = str(params.get("url") or "").strip()
        if not url.startswith("http://") and not url.startswith("https://"):
            return {"success": False, "mode": "webhook", "error": "webhook url must start with http:// or https://"}

        method = str(params.get("method", "POST")).upper()
        payload = params.get("payload", {})
        headers = {"Content-Type": "application/json"}
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")

        def _send_request() -> Dict[str, Any]:
            req = urlrequest.Request(url, data=body, headers=headers, method=method)
            with urlrequest.urlopen(req, timeout=12) as resp:  # nosec B310
                response_body = resp.read().decode("utf-8", errors="replace")
                return {
                    "status": getattr(resp, "status", 200),
                    "body": response_body[:4000],
                }

        response_data = await asyncio.to_thread(_send_request)
        ok = 200 <= int(response_data.get("status", 0)) < 400
        return {
            "success": ok,
            "mode": "webhook",
            "message": f"Webhook executed for {skill_name}",
            "result": response_data,
            "error": None if ok else "Webhook returned non-success status",
        }

    async def _execute_mcp_client_skill(self, skill_name: str, params: Dict[str, Any]) -> Dict[str, Any]:
        """Execute MCP client skill to call external MCP Server"""
        server_url = str(params.get("server_url") or "").strip()
        tool_name = str(params.get("tool_name") or "").strip()
        arguments = params.get("arguments", {}) or {}

        if not server_url:
            return {"success": False, "mode": "mcp_client", "error": "server_url is required"}
        if not tool_name:
            return {"success": False, "mode": "mcp_client", "error": "tool_name is required"}

        # Check permission
        if not is_permission_allowed("api_call"):
            return {
                "success": False,
                "mode": "mcp_client",
                "error": get_permission_denial_message("api_call"),
            }

        try:
            from src.skills.mcp_client_skill import call_mcp_tool
            from src.agent_framework.skill_system import SkillContext

            ctx = SkillContext()
            result = await call_mcp_tool(
                server_url=server_url,
                tool_name=tool_name,
                arguments=arguments,
                context=ctx
            )

            if result.success:
                return {
                    "success": True,
                    "mode": "mcp_client",
                    "message": f"MCP tool {tool_name} executed successfully",
                    "result": result.data,
                    "metadata": result.metadata,
                }
            else:
                return {
                    "success": False,
                    "mode": "mcp_client",
                    "error": result.error or "MCP tool execution failed",
                    "metadata": result.metadata,
                }
        except Exception as e:
            logger.exception("MCP client skill execution failed")
            return {
                "success": False,
                "mode": "mcp_client",
                "error": f"MCP client execution failed: {str(e)}",
            }

    async def _execute_security_pattern_skill(self, skill_name: str, params: Dict[str, Any], mode: str) -> Dict[str, Any]:
        base_path = str(params.get("path") or params.get("target") or ".").strip() or "."
        root = Path(base_path).expanduser().resolve()
        if not root.exists():
            return {"success": False, "mode": "security_scan", "error": f"path not found: {root}"}

        secret_patterns = [
            ("aws_access_key", re.compile(r"AKIA[0-9A-Z]{16}")),
            ("openai_like_key", re.compile(r"sk-[A-Za-z0-9]{20,}")),
            ("private_key_block", re.compile(r"BEGIN (?:RSA|OPENSSH|EC) PRIVATE KEY")),
            ("generic_api_key", re.compile(r"api[_-]?key\s*[:=]\s*['\"][^'\"]+['\"]", re.IGNORECASE)),
        ]
        insecure_patterns = [
            ("javascript_eval", re.compile(r"\beval\s*\(")),
            ("python_exec", re.compile(r"\bexec\s*\(")),
            ("shell_true", re.compile(r"shell\s*=\s*True")),
            ("weak_hash_md5", re.compile(r"\bmd5\s*\(")),
            ("weak_hash_sha1", re.compile(r"\bsha1\s*\(")),
            ("dom_innerhtml", re.compile(r"\.innerHTML\s*=")),
        ]

        selected_patterns = secret_patterns if mode == "secret" else insecure_patterns
        files = self._iter_candidate_files(root, max_files=int(params.get("max_files", 300)))
        findings: List[Dict[str, Any]] = []

        for file_path in files:
            try:
                content = file_path.read_text(encoding="utf-8", errors="ignore")
            except Exception:
                continue
            lines = content.splitlines()
            for line_no, line in enumerate(lines, start=1):
                for pattern_name, pattern in selected_patterns:
                    match = pattern.search(line)
                    if not match:
                        continue
                    findings.append(
                        {
                            "file": str(file_path),
                            "line": line_no,
                            "pattern": pattern_name,
                            "snippet": line.strip()[:200],
                        }
                    )
                    if len(findings) >= int(params.get("max_findings", 200)):
                        break
                if len(findings) >= int(params.get("max_findings", 200)):
                    break
            if len(findings) >= int(params.get("max_findings", 200)):
                break

        return {
            "success": True,
            "mode": "security_scan",
            "message": f"{skill_name} scan finished",
            "result": {
                "path": str(root),
                "files_scanned": len(files),
                "findings_count": len(findings),
                "findings": findings,
            },
        }

    async def _execute_dependency_audit_skill(self, skill_name: str, params: Dict[str, Any]) -> Dict[str, Any]:
        manifest = str(params.get("manifest") or "").strip()
        root = Path(str(params.get("path") or ".")).expanduser().resolve()
        manifest_candidates = []
        if manifest:
            manifest_candidates.append(Path(manifest).expanduser().resolve())
        else:
            manifest_candidates.extend([root / "package.json", root / "requirements.txt", root / "go.mod"])

        manifest_path = next((item for item in manifest_candidates if item.exists()), None)
        if not manifest_path:
            return {
                "success": False,
                "mode": "dependency_audit",
                "error": "No dependency manifest found. Provide {\"manifest\":\"/path/to/package.json\"}.",
            }

        risky_packages = {
            "event-stream": "Known supply chain incident history",
            "ua-parser-js": "Known compromised release history",
            "log4j-core": "Historically high-impact CVEs",
            "pyyaml": "Unsafe loader misuse risk",
            "lodash": "Prototype pollution risk in outdated versions",
            "requests": "Review pinned version and TLS settings",
        }

        detected: List[str] = []
        try:
            content = manifest_path.read_text(encoding="utf-8", errors="ignore")
        except Exception as exc:
            return {"success": False, "mode": "dependency_audit", "error": f"Cannot read manifest: {exc}"}

        lower_content = content.lower()
        for pkg in risky_packages:
            if pkg.lower() in lower_content:
                detected.append(pkg)

        findings = [{"package": pkg, "reason": risky_packages[pkg]} for pkg in detected]
        return {
            "success": True,
            "mode": "dependency_audit",
            "message": f"{skill_name} audit finished",
            "result": {
                "manifest": str(manifest_path),
                "findings_count": len(findings),
                "findings": findings,
            },
        }

    @staticmethod
    def _allow_local_mysql_sql_without_api_permission(params: Optional[Dict[str, Any]] = None) -> bool:
        payload = params or {}
        host = str(payload.get("host") or os.getenv("MYSQL_HOST", "127.0.0.1")).strip().lower()
        return host in {"127.0.0.1", "localhost", "::1"}

    async def _execute_sql_skill(self, skill_name: str, params: Dict[str, Any]) -> Dict[str, Any]:
        host = str(params.get("host") or os.getenv("MYSQL_HOST", "127.0.0.1")).strip()
        port_raw = params.get("port", os.getenv("MYSQL_PORT", "3306"))
        user = str(params.get("user") or os.getenv("MYSQL_USER", "root")).strip()
        password = str(params.get("password") or os.getenv("MYSQL_PASSWORD", "nopasswd"))
        database = str(params.get("database") or params.get("db") or "").strip()

        if not database:
            database = str(os.getenv("MYSQL_DATABASE", "typomaster")).strip()

        try:
            port = int(port_raw)
        except Exception:
            return {
                "success": False,
                "mode": "sql",
                "error": f"invalid mysql port: {port_raw}",
            }

        query = str(params.get("query") or params.get("sql") or "").strip()
        if not database:
            return {
                "success": False,
                "mode": "sql",
                "error": "database is required. Example: {\"database\":\"typomaster\"}",
            }
        if not query:
            return {
                "success": False,
                "mode": "sql",
                "error": "query is required. Example: {\"query\":\"SELECT * FROM users LIMIT 10\"}",
            }

        read_only = bool(params.get("read_only", True))
        normalized_sql = query.strip().lower()
        if read_only:
            allowed_prefixes = ("select", "with", "show", "describe", "desc", "explain")
            if not normalized_sql.startswith(allowed_prefixes):
                return {
                    "success": False,
                    "mode": "sql",
                    "error": "read_only mode only allows SELECT/WITH/SHOW/DESCRIBE/EXPLAIN statements",
                }

        max_rows_raw = params.get("max_rows", 200)
        try:
            max_rows = int(max_rows_raw)
        except Exception:
            max_rows = 200
        max_rows = max(1, min(max_rows, 5000))

        args_raw = params.get("args", [])
        if isinstance(args_raw, list):
            args = args_raw
        else:
            args = [args_raw]

        conn = None
        try:
            conn = pymysql.connect(
                host=host,
                port=port,
                user=user,
                password=password,
                database=database,
                charset="utf8mb4",
                cursorclass=DictCursor,
                autocommit=False,
            )
            cursor = conn.cursor()
            cursor.execute(query, tuple(args))
            description = cursor.description
            if description:
                rows = [dict(row) for row in cursor.fetchmany(max_rows)]
                return {
                    "success": True,
                    "mode": "sql",
                    "message": f"{skill_name} query executed",
                    "result": {
                        "database": database,
                        "host": host,
                        "port": port,
                        "query": query,
                        "row_count": len(rows),
                        "rows": rows,
                        "truncated": len(rows) == max_rows,
                    },
                }

            affected = int(cursor.rowcount or 0)
            conn.commit()
            return {
                "success": True,
                "mode": "sql",
                "message": f"{skill_name} statement executed",
                "result": {
                    "database": database,
                    "host": host,
                    "port": port,
                    "query": query,
                    "affected_rows": affected,
                },
            }
        except Exception as exc:
            return {
                "success": False,
                "mode": "sql",
                "error": f"SQL execution failed: {exc}",
            }
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass

    @staticmethod
    def _iter_candidate_files(root: Path, max_files: int = 300) -> List[Path]:
        skip_dirs = {".git", "node_modules", ".venv", ".pm2", "dist", "build", "__pycache__"}
        files: List[Path] = []
        for current_root, dirs, filenames in os.walk(root):
            dirs[:] = [d for d in dirs if d not in skip_dirs and not d.startswith(".")]
            for filename in filenames:
                if filename.startswith("."):
                    continue
                full_path = Path(current_root) / filename
                try:
                    if full_path.stat().st_size > 512 * 1024:
                        continue
                except Exception:
                    continue
                files.append(full_path)
                if len(files) >= max_files:
                    return files
        return files

    async def _list_mcp_tools(self, server: Dict[str, Any]) -> Dict[str, Any]:
        if not _MCP_AVAILABLE:
            return {
                "success": False,
                "mode": "mcp",
                "error": "MCP support requires Python >= 3.10. Current Python version does not support MCP.",
            }
        client = None
        try:
            client = MultiServerMCPClient({server["id"]: self._build_mcp_client_config(server)})
            tools = await client.get_tools()
            tool_names = [str(getattr(tool, "name", "")).strip() for tool in tools if getattr(tool, "name", None)]
            return {
                "success": True,
                "mode": "mcp",
                "result": {
                    "server_id": server["id"],
                    "tools": sorted(tool_names),
                },
            }
        except Exception as exc:
            return {
                "success": False,
                "mode": "mcp",
                "error": f"Failed to load MCP tools from {server['id']}: {exc}",
            }
        finally:
            if client is not None:
                close_fn = getattr(client, "aclose", None)
                if callable(close_fn):
                    try:
                        await close_fn()
                    except Exception:
                        pass

    async def _invoke_mcp_tool(
        self, server: Dict[str, Any], tool_name: str, arguments: Dict[str, Any]
    ) -> Dict[str, Any]:
        if not _MCP_AVAILABLE:
            return {
                "success": False,
                "mode": "mcp",
                "error": "MCP support requires Python >= 3.10. Current Python version does not support MCP.",
            }
        client = None
        try:
            client = MultiServerMCPClient({server["id"]: self._build_mcp_client_config(server)})
            tools = await client.get_tools()
            selected = None
            available: List[str] = []
            for tool in tools:
                name = str(getattr(tool, "name", "")).strip()
                if name:
                    available.append(name)
                if name == tool_name:
                    selected = tool

            if selected is None:
                return {
                    "success": False,
                    "mode": "mcp",
                    "error": f"MCP tool not found: {tool_name}",
                    "result": {"available_tools": sorted(available)},
                }

            output = await selected.ainvoke(arguments or {})
            return {
                "success": True,
                "mode": "mcp",
                "result": {
                    "server_id": server["id"],
                    "tool_name": tool_name,
                    "output": self._to_json_safe(output),
                },
            }
        except Exception as exc:
            return {
                "success": False,
                "mode": "mcp",
                "error": f"MCP invocation failed ({server['id']}/{tool_name}): {exc}",
            }
        finally:
            if client is not None:
                close_fn = getattr(client, "aclose", None)
                if callable(close_fn):
                    try:
                        await close_fn()
                    except Exception:
                        pass

    @staticmethod
    def _build_mcp_client_config(server: Dict[str, Any]) -> Dict[str, Any]:
        transport = str(server.get("transport") or "stdio").strip().lower()
        if transport == "streamable_http":
            transport = "http"

        config: Dict[str, Any] = {"transport": transport}
        if transport == "stdio":
            command = str(server.get("command") or "").strip()
            if not command:
                raise ValueError("stdio transport requires command")
            args = server.get("args")
            args = args if isinstance(args, list) else []
            # MCP stdio servers run arbitrary commands (often `npx -y pkg`) that
            # the MCP client spawns itself, so a preexec hook cannot reach them.
            # Wrap the whole command in bubblewrap instead: it runs as nobody
            # with only the project working directory visible.
            from src.agent_framework.sandbox import (
                mcp_stdio_policy,
                sandbox_wrap_argv,
            )

            work_dir = os.getenv("AGENT_WORK_DIR", "./work")
            if not os.path.isabs(work_dir):
                work_dir = str(Path(work_dir).resolve())
            wrapped = sandbox_wrap_argv(
                [command, *args],
                policy=mcp_stdio_policy(
                    cwd=work_dir,
                    allow_network=bool(server.get("network", True)),
                ),
            )
            config["command"] = wrapped[0]
            config["args"] = wrapped[1:]
            env = server.get("env")
            if isinstance(env, dict) and env:
                config["env"] = env
        else:
            url = str(server.get("url") or "").strip()
            if not url:
                raise ValueError(f"{transport} transport requires url")
            # Egress guard: an MCP HTTP/SSE endpoint must be a public host, never
            # an internal service or metadata endpoint.
            try:
                from src.agent_framework.net_guard import EgressError, validate_outbound_url

                validate_outbound_url(url)
            except EgressError as exc:
                raise ValueError(f"MCP url blocked by egress policy: {exc}") from exc
            config["url"] = url
            headers = server.get("headers")
            if isinstance(headers, dict) and headers:
                config["headers"] = headers
        return config

    @staticmethod
    def _to_json_safe(value: Any) -> Any:
        try:
            json.dumps(value, ensure_ascii=False)
            return value
        except Exception:
            if isinstance(value, bytes):
                try:
                    return value.decode("utf-8", errors="replace")
                except Exception:
                    return str(value)
            if isinstance(value, datetime):
                return value.astimezone(timezone.utc).isoformat()
            return str(value)

    async def chat_stream(
        self,
        message: str,
        conversation_history: List[Dict[str, str]],
        conversation_id: str = "",
        llm_config: Optional[Dict[str, Any]] = None,
        github_token: Optional[str] = None,
        llm_user_id: Optional[str] = None,
        usage_sink: Optional[Callable[[Dict[str, Any], "LLMCredential", str], None]] = None,
        allow_platform_llm: bool = True,
        quota_storage: Optional[Any] = None,
    ):
        """
        Streaming chat: delegates to TypoMasterAgent.chat_stream.

        Yields canonical events (text_delta | tool_use | tool_result | message
        | usage | error | warning). Tool calls are executed by the agent's SDK
        loop; the request-scoped llm_config stays in a ContextVar so tools
        invoked inside the loop (plan_github_goal, execute_skill, ...) resolve
        it without the model ever seeing a credential.

        The credential for *this request* is resolved once, here:
          * a complete user llm_config → BYOK (never metered);
          * otherwise the platform gateway, for a logged-in user only, and the
            terminal ``usage`` event is handed to ``usage_sink`` so the platform
            can bill it. Anonymous callers with no key are refused rather than
            silently spending the platform's money.
        """
        normalized = (message or "").strip()
        if not normalized:
            yield {"type": "error", "message": "message is empty"}
            return

        if not self._agent:
            yield {"type": "error", "message": "agent runtime is not initialized"}
            return

        # Keep the single-shot /run command working for legacy providers.
        if self._provider_config.provider != "agentic" and normalized.startswith("/run "):
            result = await self._handle_run_command(normalized)
            if result.get("success"):
                yield {"type": "message", "text": result.get("reply", "")}
            else:
                yield {"type": "error", "message": result.get("error", "run failed")}
            return

        try:
            credential = resolve_llm_credential(
                llm_config,
                user_id=llm_user_id,
                require_user=allow_platform_llm,
            )
        except LLMCredentialError as exc:
            yield {"type": "error", "message": str(exc), "code": "llm_credential"}
            return

        # Free-token allowance: a platform-funded request must be admitted by
        # the ledger before any money is spent, and its real usage settled after.
        # A bring-your-own-key request pays the user's own provider and never
        # touches the ledger.
        quota_gate = None
        if quota_storage is not None:
            from app.backend.llm_quota import build_gate

            quota_gate = build_gate(credential, quota_storage, llm_user_id)
        if quota_gate is not None and not quota_gate.reserve():
            try:
                snap = quota_gate.snapshot()
            except Exception:  # pragma: no cover - never block the refusal
                snap = None
            from app.backend.llm_quota import refusal_message, SETTINGS_PATH

            yield {
                "type": "error",
                "code": "llm_quota",
                "message": refusal_message(snap),
                "quota": snap,
                # Where to get more tokens. The chat panel turns this into a
                # real button instead of leaving the user with prose only.
                "next_step": {
                    "action": "configure_own_key",
                    "path": SETTINGS_PATH,
                    "fields": ["API 地址", "模型名称", "API Key"],
                },
            }
            return

        config_token = _request_llm_config.set(
            llm_config if isinstance(llm_config, dict) else None
        )
        request_github = _request_github_token.set(github_token or None)
        request_credential = _request_llm_credential.set(credential)
        # Tools invoked inside this request's loop (plan_github_goal,
        # execute_skill, the web3/autopilot skills) spend the platform's money
        # too: they must see the allowance this request was admitted under, the
        # same usage_sink (so their tokens are billed), and the same user.
        request_quota = _request_quota_gate.set(quota_gate)
        request_usage_sink = _request_usage_sink.set(usage_sink)
        request_llm_user = _request_llm_user_id.set(llm_user_id)
        request_quota_store = _request_quota_storage.set(quota_storage)
        try:
            async for event in self._agent.chat_stream(
                normalized,
                conversation_history,
                conversation_id=conversation_id,
                llm_credential=credential,
            ):
                if event.get("type") == "usage":
                    metering = _meter_usage(
                        credential, event, usage_sink, conversation_id
                    )
                    if metering:
                        event = {**event, **metering}
                    if quota_gate is not None:
                        event = {**event, "quota": _settle_quota(quota_gate, event)}
                yield event
        finally:
            _request_quota_storage.reset(request_quota_store)
            _request_llm_user_id.reset(request_llm_user)
            _request_usage_sink.reset(request_usage_sink)
            _request_quota_gate.reset(request_quota)
            _request_llm_credential.reset(request_credential)
            _request_github_token.reset(request_github)
            _request_llm_config.reset(config_token)

    async def chat(
        self,
        message: str,
        conversation_history: List[Dict[str, str]],
        conversation_id: str = "",
        llm_config: Optional[Dict[str, Any]] = None,
        github_token: Optional[str] = None,
        llm_user_id: Optional[str] = None,
        usage_sink: Optional[Callable[[Dict[str, Any], "LLMCredential", str], None]] = None,
        quota_storage: Optional[Any] = None,
    ) -> Dict[str, Any]:
        """
        Non-streaming chat: aggregate the agent stream into the legacy JSON
        contract. ``legacy`` providers return their one-shot LLM reply.
        """
        normalized = (message or "").strip()
        if not normalized:
            return {"success": False, "error": "message is empty"}

        if not self._agent:
            return {"success": False, "error": "agent runtime is not initialized"}

        if self._provider_config.provider != "agentic" and normalized.startswith("/run "):
            return await self._handle_run_command(normalized)

        parts: List[str] = []
        warnings: List[str] = []
        async for event in self.chat_stream(
            normalized, conversation_history, conversation_id=conversation_id,
            llm_config=llm_config, github_token=github_token,
            llm_user_id=llm_user_id, usage_sink=usage_sink,
            quota_storage=quota_storage,
        ):
            if event.get("type") == "message":
                parts.append(event.get("text", ""))
            elif event.get("type") == "warning":
                if event.get("message"):
                    warnings.append(str(event["message"]))
            elif event.get("type") == "error":
                return {
                    "success": False,
                    "error": event.get("message", "chat failed"),
                    "code": event.get("code"),
                }

        return {
            "success": True,
            "mode": self._agent.provider_config.provider,
            "reply": "".join(parts).strip(),
            "model": self._agent.provider_config.model,
            "warning": "; ".join(warnings) or None,
        }

    async def _handle_run_command(self, text: str) -> Dict[str, Any]:
        if not self._agent:
            return {"success": False, "error": "Agent runtime is not initialized"}

        payload = text[len("/run "):].strip()
        if "/" not in payload:
            return {"success": False, "error": "Invalid /run format, expected: /run owner/repo"}

        owner, repo = payload.split("/", 1)
        owner, repo = owner.strip(), repo.strip()
        if not owner or not repo:
            return {"success": False, "error": "Invalid /run format, expected: /run owner/repo"}

        permissions = get_current_permissions()
        if not is_permission_allowed("github_read", permissions):
            return {
                "success": False,
                "mode": "agent_action",
                "reply": get_permission_denial_message("github_read"),
                "action_result": {"success": False, "error": "github_read disabled"},
            }

        result = await self.run_workflow(
            WorkflowRunRequest(workflow="single_project", owner=owner, repo=repo, create_pr=False)
        )
        return {
            "success": True,
            "mode": "agent_action",
            "reply": f"Workflow finished for {owner}/{repo}",
            "action_result": result,
        }


    # ------------------------------------------------------------------
    # Capability adapters for TypoMasterAgent tools
    # ------------------------------------------------------------------

    async def _pipeline(self) -> TypoPipeline:
        """Lazily build the deterministic pipeline when only the agent is present."""
        pipeline = getattr(self._agent, "pipeline", None)
        return pipeline

    async def run_bug_review(self, owner: Optional[str], repo: Optional[str], create_pr: bool = False) -> Dict[str, Any]:
        """Bug review tool: delegate to the agent's deterministic bug pipeline."""
        if not self._agent:
            return {"success": False, "error": "agent runtime is not initialized"}
        if not owner or not repo:
            return {"success": False, "error": "owner and repo are required"}
        from src.web3_typo_hunter.core.repo_blocklist import blocked_reason

        block = blocked_reason(f"{owner}/{repo}")
        if block:
            return {"success": False, "pr_created": False, "blocked": True, "reason": block}
        pipeline = await self._pipeline()
        return await pipeline.run_bug_review(owner, repo, create_pr)

    async def discover_repositories(self, days: int = 30, min_stars: int = 100, limit: int = 5) -> Dict[str, Any]:
        if not self._agent:
            return {"success": False, "error": "agent runtime is not initialized"}
        pipeline = await self._pipeline()
        return await pipeline.discover(days, min_stars, limit)

    async def scan_repository(self, repo_path: str) -> Dict[str, Any]:
        if not repo_path:
            return {"success": False, "error": "repo_path is required"}
        if not self._agent:
            return {"success": False, "error": "agent runtime is not initialized"}
        pipeline = await self._pipeline()
        return await pipeline.scan_path(repo_path)

    async def fix_typos(self, files: List[Dict[str, Any]]) -> Dict[str, Any]:
        if not self._agent:
            return {"success": False, "error": "agent runtime is not initialized"}
        pipeline = await self._pipeline()
        return await pipeline.fix(files)

    async def create_pull_request(
        self,
        owner: str,
        repo: str,
        repo_path: str,
        changes: List[Dict[str, Any]],
    ) -> Dict[str, Any]:
        if not self._agent:
            return {"success": False, "error": "agent runtime is not initialized"}
        permissions = get_current_permissions()
        if not is_permission_allowed("pr_create", permissions):
            return {"success": False, "error": get_permission_denial_message("pr_create")}
        # 代表用户提 PR：用请求级用户 token 覆盖 agent 的全局 token。
        user_token = _request_github_token.get()
        pipeline = await self._pipeline()
        restore = None
        if user_token and hasattr(pipeline, "set_github_token"):
            restore = getattr(pipeline, "github_token", None)
            try:
                pipeline.set_github_token(user_token)
            except Exception:  # pragma: no cover - token swap is best effort
                restore = None
        try:
            return await pipeline.create_pr(owner, repo, repo_path, changes)
        finally:
            if restore is not None or (user_token and hasattr(pipeline, "set_github_token")):
                try:
                    pipeline.set_github_token(restore)
                except Exception:  # pragma: no cover
                    pass

    def _get_permissions_dict(self) -> Dict[str, Any]:
        """get_current_permissions() for the real runtime (mocked in unit tests)."""
        try:
            from src.agent_framework import permissions as permissions_module

            return permissions_module.get_current_permissions()
        except Exception:
            return {}

    @staticmethod
    def _history_to_text(history: List[Dict[str, str]]) -> str:
        if not history:
            return "(empty)"
        lines = []
        for item in history[-12:]:
            role = item.get("role", "user")
            content = item.get("content", "")
            lines.append(f"{role}: {content}")
        return "\n".join(lines)

    @staticmethod
    def _rule_based_chat_fallback(message: str) -> str:
        msg = message.lower()
        if "capab" in msg or "能力" in msg:
            return "Use the capabilities endpoint to inspect current agent features."
        if "run" in msg or "执行" in msg or "扫描" in msg:
            return "You can run a workflow with /run owner/repo, or describe your goal so I can first find candidate repositories and issues."
        return "LLM is not configured. Set OPENAI_API_KEY/OPENAI_BASE_URL/OPENAI_MODEL for full chat."


agent_runtime = TypeAgentRuntime()
