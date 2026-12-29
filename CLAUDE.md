# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project Overview

Typo Master is a modular agent system for finding/fixing typos in GitHub repos, with product UI for conversational interaction. Three layers:

- **Agent Framework** (`src/agent_framework/`): Core agent infrastructure (lifecycle, tools, memory, permissions). The conversational loop is Claude Agent SDK-driven; the deterministic typo workflow underneath it is LangGraph state graphs.
- **Product Interface** (`app/`): FastAPI backend + React frontend for chat-based interaction
- **CLI** (`src/scripts/`): Batch operations via command line

## 核心指标：有价值的 PR（唯一优先级）

产品所有功能最终只为一个指标服务：**合并且被维护者认为有价值的 PR / 提交的 PR**（按月滚动、按仓库加权）。
定义、基线、度量口径与路线图见 [docs/design/2026-12-30-pr-quality-metric.md](docs/design/2026-12-30-pr-quality-metric.md)；历史审计见 [docs/audits/2026-12-30-pr-output-value.md](docs/audits/2026-12-30-pr-output-value.md)。

**开发约定（后续所有需求都必须遵守）：**

1. **每个需求先写一句对核心指标的预期影响**：提升哪项过程指标（过闸候选率 / 查重干净率 / 平均体量 / 维护者负反馈率）、为什么、怎么验证（干跑或单测）。写不出影响的需求先做调研。
2. **默认不增加提交量**："提更多 PR"的改动（扩词、放宽阈值、加压频率）必须同时给出质量不降的证据（过闸率、查重干净率、历史回判不恶化）。宁可少提，不可骚扰。
3. **反骚扰是硬约束**：拉黑、30 天冷却、待评审堆积上限、同一 (repo, 文件, 错词) 去重，任何新增提交路径都要经过 `check_candidate(repo_gate=True)` 或 `should_skip_repo`，绕过即缺陷。
4. **先干跑再上线**：改候选生成/排序/闸门的，必须先在真实仓干跑（`.vibe-anchor/goal/sessions/*/t3_dryrun.py`、`t4_dryrun.py` 模式）拿数字对比；**未经用户明确授权不提交真实 PR**。
5. **指标进汇报**：autopilot 与验收报告必须带过程指标（候选数 / 过闸数 / 被查重挡掉数 / 预计 diff 体量），不能只报 `prs_created`。

## Commands

### Services (PM2)

```bash
./start.sh                          # Start all services via PM2 (backend + frontend)
./scripts/pm2_status.sh             # Check service status
./scripts/pm2_logs.sh 100           # View logs (last N lines)
./scripts/pm2_stop_all.sh           # Stop all services and clear ports
```

Manual startup (for development with hot reload):
```bash
python app/backend/run.py           # Backend on :50120 (uvicorn with --reload)
cd app/frontend && npm run dev      # Frontend on :50121 (vite)
```

Service endpoints: Frontend `http://127.0.0.1:50121`, Backend API `http://127.0.0.1:50120/api/v1`, Health `http://127.0.0.1:50120/api/v1/health`

### Install Dependencies

```bash
pip install -r requirements.txt && pip install -e .       # Core Python deps
pip install -r app/backend/requirements.txt                # Backend API deps
cd app/frontend && npm install                             # Frontend deps
```

Python environment: `venv311/` (Python 3.11)

### Testing

```bash
# Python tests (pytest)
pytest tests/ -v --tb=short              # All tests
pytest tests/ -v -m unit                 # Unit only
pytest tests/ -v -m integration          # Integration only
pytest tests/ -v -m "not slow"           # Skip slow tests
pytest tests/path/to/test_file.py::test_name -v  # Single test
python run_tests.py unit                 # Helper runner

# Frontend tests
cd app/frontend && npm test              # vitest

# Coverage
pytest tests/ --cov=src --cov-report=html
```

Test markers: `unit`, `integration`, `e2e`, `slow`, `database`, `regression`, `security`, `critical`

### Code Quality

```bash
make format     # black src/ tests/
make lint       # flake8 + black --check + mypy
make lint-fix   # auto-fix lint issues
make test-unit  # unit tests only
```

## Architecture

### Request Flow

```
Frontend (React/Ant Design) → Backend API (FastAPI :50120)
  → Agent Runtime (app/agent/runtime.py: TypeAgentRuntime)
    → TypoMasterAgent (src/agents/typo_master_agent.py)
      → agentic loop (Claude Agent SDK): decide → call tools → read results → next step
        tools: run_typo_workflow | run_bug_review | discover_repositories | plan_github_goal
               scan_repository | fix_typos | create_pull_request
               execute_skill | list_capabilities | call_mcp_tool
      → TypoPipeline (LangGraph graphs: clone → scan → quality → fix → decide → PR → report)
```

### Agent System

`TypoMasterAgent` (`src/agents/typo_master_agent.py`) is the single product agent. Its conversational loop is Claude-SDK-driven (`src/agent_framework/claude_sdk_runtime.py` for transport, `agent_tools.py` for tool schemas/handlers): the model chooses which capability to call, reads the structured result, and decides the next step. The deterministic typo/bug domain steps live in `TypoPipeline`, and its workflows are driven by **LangGraph** state graphs in `src/agents/typo_workflow_graph.py` (single-project + batch; conditional edges short-circuit on error / "nothing to fix"). Those graphs are exposed to the loop as tools. `src/agents/coordinator_agent.py` is now a backwards-compatible alias for `TypoMasterAgent`.

### Agent Framework (`src/agent_framework/`)

- `base_agent.py`: Abstract base with lifecycle hooks
- `llm_client.py`: OpenAI-compatible API client — **forces UTF-8 encoding** at line 175 (`response.encoding = "utf-8"`) to handle `text/event-stream` responses missing charset
- `tool_system.py`: Tool registration and execution
- `permissions.py`: Fine-grained permission matrix for dangerous operations (git push, PR create, etc.)

### Product Backend (`app/backend/`)

FastAPI server providing conversation management, async workflow execution (queued → running → succeeded/failed via MySQL), skill registry, and MCP server integration over SSE.

Key endpoints:
- `POST /api/v1/conversations/{id}/messages` — Chat
- `POST /api/v1/agent/workflows` — Start async workflow (returns task_id immediately)
- `GET /api/v1/agent/workflows/{task_id}` — Poll workflow status
- `POST /api/v1/skills/execute` — Execute skill
- `GET /api/v1/capabilities` — List capabilities

### Agent Runtime Adapter (`app/agent/`)

Bridges FastAPI to TypoMasterAgent:
- `runtime.py`: Singleton `TypeAgentRuntime` — owns the `TypoMasterAgent`, exposes `execute_skill` / `run_workflow` / MCP and implements the tool adapters (`scan_repository`, `fix_typos`, `create_pull_request`, `run_bug_review`, `discover_repositories`)
- `registry.py`: In-memory skill + MCP server registry, loads built-in skills on startup
- `mcp_agent_adapter.py` + `mcp_sse_server.py`: Exposes agent capabilities as MCP Tools over SSE

### Frontend (`app/frontend/`)

React 18 + TypeScript + Ant Design + Vite. Uses `react-router-dom` v7 for routing, `vitest` for testing.

### Repo Memory Layer (`src/web3_typo_hunter/core/`)

Three complementary memories:
- `repo_progress.py`: per `(repo, kind)` progress (`not_started → analyzed → attempted → pr_open → merged/rejected/skipped`), so we can tell "already merged a typo PR but never tried bugs here". Kinds: `typo, bug, security, docs, issue`.
- `repo_blocklist.py`: **user-level** blocklist (`block_repo` / `owner`), enforced **before analysis** (no clone, no scoring, no PR). Supports reasons and temporary windows; `unblock` restores.
- `pr_memory.py`: automatic PR-level anti-spam (blacklist / 30-day quiet after rejection / pending cap / daily budget), plus merged-vs-rejected titles fed to the PR writer as style samples.

### PR Memory (`src/web3_typo_hunter/core/pr_memory.py`)

Every PR attempt is remembered per repository (`data/pr_memory.jsonl`, gitignored). Before any submit, `should_skip_repo(repo, create_pr=...)` gates:
blacklisted repos (maintainer blocked us / asked us to stop) are never re-submitted; a PR closed-without-merge puts the repo in a 30-day quiet period; at most 2 PRs may be awaiting review per repo; a global daily budget (`DEFAULT_MAX_PRS_PER_DAY`) stops cascading submissions. `refresh_pr_states()` polls our own past PRs so merged/closed outcomes land in memory automatically. All entries are scrubbed of secrets before writing.

### Authentication vs Authorization (`app/backend/credentials.py`, `credential_store.py`, `github_app.py`)

**Login ≠ Authorization.** Login is GitHub OAuth (identity only). Opening PRs needs a *separate* write authorization, and the product supports **four methods** with very different capabilities:
- `oauth_app` — OAuth App token; broad (`repo` = all accessible repos, or `public_repo`), long-lived.
- `github_app` — GitHub App user-to-server token; **fine-grained permissions, repo-scoped, 8h token + 6-month refresh token** (auto-refreshed before use via `_refresh_app_token`). Recommended for a customer-facing product.
- `pat_classic` — classic PAT; broad like OAuth App.
- `pat_fine` — fine-grained PAT; repo-scoped + per-permission.

`github_accounts.credential_type` / `credential_level` / `refresh_token_encrypted` / `token_expires_at` store this. `POST /auth/github/token` binds a user-pasted PAT — it is **verified against GitHub `/user`** first (`credential_store.inspect_token`), never trusting the client's claimed identity, then encrypted (fail closed without the key). `GET /auth/github/credential-kinds` exposes the methods; `GET /auth/github/url?method=github_app|oauth_app` picks the flow. PR creation is gated by `_active_account_can_write` (OAuth/classic need a repo scope; App/fine-grained are permitted by their own permissions). Secrets are never logged — only `token_fingerprint`.

**Session & revocation.** Access JWT is short-lived; `POST /auth/refresh` mints a new one from a refresh JWT signed with a derived key (an access token can never be used as a refresh token, and vice versa); the frontend refreshes silently on 401. OAuth `state` nonces are single-use (`consume_state_once`, in-memory, 10-min TTL) so a captured callback can't be replayed. Logout/unbind revoke the GitHub grant (`DELETE /applications/{client_id}/grant` for OAuth, `.../token` for App), best-effort; `POST /auth/logout {"revoke_github":true}` revokes all bound accounts. `/auth/me` and `/capabilities` surface `environment_warnings()` when `JWT_SECRET` is the insecure default or the encryption key is missing.

### Multi-account GitHub Binding (`app/backend/oauth_state.py`, `storage.github_accounts`)

One product user can bind **multiple** GitHub accounts (`github_accounts` table: account_id, user_id, github_id unique, encrypted token, scopes, is_primary; `users.active_github_account_id` picks the acting account). Endpoints: `GET /auth/github/url` (anonymous → `login` state; logged-in → `link` state), `GET /auth/github/accounts`, `POST /auth/github/accounts/{id}/activate`, `DELETE /auth/github/accounts/{id}`. **OAuth `state` is a signed, 10-min JWT carrying purpose + user_id and is always verified** — an absent/forged/expired state is a 400 (CSRF / account-binding protection). `_resolve_user_github_token` returns the **active account's** decrypted token; the legacy per-user `users.github_token_encrypted` remains a fallback for migration.

### GitHub OAuth & Per-User Tokens (`app/backend/auth.py`, `token_cipher.py`)

Login is GitHub OAuth; `GITHUB_OAUTH_SCOPE` (default `read:user,user:email,repo`) decides what the product may do on the user's behalf. **PR actions run as the logged-in user, never a shared server token**: the callback encrypts the GitHub access token (Fernet, key `GITHUB_TOKEN_ENCRYPTION_KEY`) and stores it on the `users` row (`github_token_encrypted` / `github_scopes`); `_resolve_user_github_token` prefers an explicit token, else the user's stored one. `POST /agent/workflows` with `create_pr=true` returns **403** when a logged-in user has no repo-scoped token (asks them to re-authorize) instead of borrowing the server token. SSE chat passes the user token through a ContextVar so tools inside the SDK loop act as them. `/auth/me` exposes `has_github_token`/`can_write`; `/capabilities` exposes `github_auth`. Without the encryption key, tokens are **not stored at all** (fail closed, never plaintext).

### PR Quality Gate (`src/web3_typo_hunter/core/pr_quality.py`)

Every submit path (typo/bug/security/issue/translation/agent tool) calls `check_candidate(...)` **before** writing to GitHub. It rejects: too few typo fixes (`pr.min_typos_for_pr`, default 3), repos below `pr.min_stars_for_pr` (default 100), suspicious targets (lock/version files, dotfiles, URLs), oversized diffs, and copy containing template/AI markers. Verdicts carry a stable `code` (`too_small`, `suspicious_target`, `low_value_repo`, `templated_copy`). Typo work is **bundled per repo** (`submit_multiple_fixes`) so a PR fixes several typos instead of one — the main source of low-value PRs. Dry-run via `check-pr` CLI / `check_pr_quality` agent tool. Maintainer feedback on closed PRs is learned (`refresh_rejection_reasons`) and fed into PR copy to avoid repeating rejected styles.

### Work Kinds & Code Findings (`src/web3_typo_hunter/core/code_findings.py`)

`run_autopilot(kinds=[...])` now supports `typo, issue, translation, bug, security`. Bug/security use low-noise, line-level rules where only **auto-fixable** ones (e.g. bare `except:` → `except Exception:`) drive a single-file PR; report-only rules (eval/exec/shell=True/hardcoded keys/TLS verify off) are surfaced but never auto-edited. `TypoMasterAgent.run_bug_review` (AST pipeline) stays for deeper bug review.

### Phase 2/3 Modules

Beyond typo hunting (`src/web3_typo_hunter/`):
- **Translation** (`translator/`): README/doc translation with language detection and caching to `.translation_cache/`
- **Issue Discovery** (`issue_finder/`): Filters open issues by difficulty, airdrop potential, PR acceptance rate

## Configuration

### Environment Variables

GitHub OAuth (product login): `GITHUB_CLIENT_ID`, `GITHUB_CLIENT_SECRET`, `GITHUB_OAUTH_SCOPE` (default `read:user,user:email,repo`), `GITHUB_TOKEN_ENCRYPTION_KEY` (required to store user tokens), `JWT_SECRET`. See `.env.example`.

LLM (required):
```bash
export OPENAI_BASE_URL="https://your-endpoint"
export OPENAI_MODEL="your-model"
export OPENAI_API_KEY="sk-xxxx"
```

MySQL (required for backend):
```bash
export MYSQL_HOST=127.0.0.1
export MYSQL_PORT=3306
export MYSQL_USER=root
export MYSQL_PASSWORD=nopasswd
export MYSQL_DATABASE=typomaster
```

### Config File

`config.yml` (gitignored) contains GitHub token, LLM settings, scanner config (file extensions, skip dirs), and permission matrix. See `config.example.yml` for template.

### PM2 Config

`ecosystem.config.js` contains hardcoded paths and env vars including API keys. The `run_prod.py` entrypoint is used by PM2 (no hot reload); `run.py` is for dev (with hot reload).

## Key Conventions

- LLM client encoding: always force `response.encoding = "utf-8"` before parsing — the API returns `text/event-stream` without charset
- Skill execution flow: Request → `main.py` → `TypeAgentRuntime` → `CoordinatorAgent.execute_skill_with_fallback()` → built-in or custom skill
- Workflows are async tasks in MySQL; task_id is returned immediately, client polls for completion
- Agent state persisted to `agent_states/` directory
- Conversations stored in ChromaDB per conversation_id
- All Python tests must use pytest markers (`@pytest.mark.unit`, etc.)
- `config.yml` is gitignored — never commit real API keys
- `venv311/` is the local Python 3.11 virtual environment
