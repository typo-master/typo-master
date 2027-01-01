# 项目现状（PROJECT_STATUS）

> 最后按实际代码核对：2027-01-01。本文件只描述**现在真实有的东西**。
> 历史叙事（"Web3 多智能体框架、120 项任务完成度 47%"）是 2025 年的规划稿，
> 已经不再对应任何真实功能，别拿它当现状看。

## 一句话

一个「GitHub 贡献助手」：用户在网页里用中文/英文描述目标，智能体用 GitHub 工具与沙箱
替他在仓库里找问题、改代码、提 PR，并自己记住哪些仓库能碰、哪些被拒过。

**唯一核心指标：合并且被维护者认为有价值的 PR**（不是提了多少 PR）。定义、基线、
度量口径与后续所有需求的约定见
[design/2026-12-30-pr-quality-metric.md](design/2026-12-30-pr-quality-metric.md)，
当前真实数字（`metrics` CLI）见
[design/2027-01-01-value-metrics.md](design/2027-01-01-value-metrics.md)。

## 三层结构

| 层 | 位置 | 现在的真实职责 |
|---|---|---|
| 产品界面 | `app/frontend/`（React 18 + TS + Ant Design + Vite） | 首页、AI 对话、Skills / MCP / 触发器 / 任务四个工作区标签页、沙箱工作区、设置、集成文档、合规页 |
| 产品后端 | `app/backend/`（FastAPI） | 登录与多 GitHub 账号、会话与流式对话、异步工作流、沙箱作业队列与 worker 注册、工作区上传/运行/产物、平台 LLM 免费额度账本 |
| 智能体 | `src/agents/` + `src/agent_framework/` | `TypoMasterAgent` 是**唯一**产品智能体：Claude Agent SDK 驱动的对话循环 + LangGraph 确定性流程（克隆→扫描→质量→修复→判定→PR→报告） |
| 自动化与记忆 | `src/web3_typo_hunter/core/` | autopilot 循环、PR 质量闸门、PR 记忆、仓库进度、提交范围、价值指标 |

## 现在真实可用的能力

### 1. 对话 + 工具（主路径）

`TypoMasterAgent` 的工具集（`src/agent_framework/agent_tools.py`）：
`run_typo_workflow`、`run_bug_review`、`discover_repositories`、`plan_github_goal`、
`scan_repository`、`fix_typos`、`create_pull_request`、`execute_skill`、
`list_capabilities`、`call_mcp_tool`、`check_pr_quality`、`check_repo_progress`、
`block_repository`、`unblock_repository`、`list_blocked_repositories`。

模型自己决定调哪个、读结构化结果、决定下一步；工具调用被 `tools=[]` /
`setting_sources=[]` / `strict_mcp_config` 隔离（见 memory `typo-master-sdk-tool-isolation`）。

### 2. PR 自动化，但带闸门

- **质量闸门** `check_candidate(...)`（`core/pr_quality.py`）：typo 数量下限、仓库星标下限、
  可疑目标（锁文件/版本文件/dotfile/URL）、diff 体量、模板/AI 文案标记 → 判定码
  `too_small` / `suspicious_target` / `low_value_repo` / `templated_copy` / `duplicate` 等。
- **提交范围** `contribution_scope`（`core/contribution_scope.py`）：**默认只碰自己的仓库**，
  别人的仓必须 opt-in（`TYPOMASTER_CONTRIBUTION_OPTIN` 或 `pr.allowed_external_repos`），
  被拉黑先于一切。见 [guides/2027-01-01-contribution-scope.md](guides/2027-01-01-contribution-scope.md)。
- **反骚扰** `pr_memory`（`core/pr_memory.py`）：拉黑、被拒后 30 天静默、同仓待评审上限、
  每日预算；`refresh_pr_states()` 回查自己提过的 PR 并写回终态；
  `backfill_from_history()` 把旧账本/日志里的历史 PR 补进记忆
  （见 [design/2027-01-01-pr-memory-backfill.md](design/2027-01-01-pr-memory-backfill.md)）。
- **价值指标** `value_metrics`（`core/value_metrics.py`）：合并率（分母只算已终结）、
  维护者负反馈率、静默关闭率、平均改动文件数、重复提交组数、按类型/按月分组。
  CLI：`metrics [--days N] [--json]`。

### 3. 沙箱工作区（已端到端跑通）

上传项目 → 在隔离环境执行命令 → 页面看 stdout 与产物 → 删除。后端 `workspace_routes.py`
（`/api/v1/workspaces` 增删查、`/{id}/run`、`/{id}/cancel`）通过 `/api/v1/sandbox` 的
作业队列派发给 worker；隔离能力（bubblewrap / slirp4netns / systemd 加固）在独立仓库
`agent-sandbox`。实测记录见 [ops/e2e-sandbox-workspace-2026-12-30.md](ops/e2e-sandbox-workspace-2026-12-30.md)。

### 4. 登录与多账号

GitHub OAuth 登录（身份）+ **独立的**写授权（OAuth App / GitHub App / classic PAT /
fine-grained PAT 四选一，`credential_type` 落库）。PR 一律以**用户自己的账号**创建；
没有可写令牌时 `/agent/workflows` 直接 403，不借用服务器令牌。令牌 Fernet 加密落库，
无密钥则一律不存（fail closed）。

### 5. 平台 LLM 额度

`/api/v1/llm/usage` 返回当前额度；`llm_quota` 只对**平台 Key** 记账（BYOK 不进账本），
月度账本用条件 UPDATE 防并发超发。`/capabilities` 在缺 `JWT_SECRET` 或加密密钥时返回
`environment_warnings()`。

## 明确没有的东西

- **没有多智能体协作**：`CoordinatorAgent` / `SkillCoordinatorAgent` / `SkillAgent` 已删除
  或只剩兼容别名，不要按"多 agent 讨论/投票"去理解代码。
- **没有自动定时提 PR**：`ecosystem.config.js` 里 autopilot 是 `autostart: false`，
  本机 `pm2 list` 为 stopped，无 crontab，无 systemd timer。要开必须显式 `pm2 start`。
- **没有真实的用户数据**：本地 + 生产库 19 个账号全部是 e2e/probe/stress 测试账号。
  详见 [audits/2027-01-01-product-value.md](audits/2027-01-01-product-value.md)。
- **没有观测**：生产 vhost 的 `access_log` 是关的，`workflow_tasks` 没有 `user_id`/`kind` 列
  ——"有没有人用、谁在用"目前无法从系统里答出来（审计 §6，需动生产，待授权）。

## 模块与文档对应

| 你想改的东西 | 先读 |
|---|---|
| 对话循环 / 工具 | [`AGENT_ARCHITECTURE.md`](AGENT_ARCHITECTURE.md)、`src/agent_framework/agent_tools.py` |
| 提 PR 的判定 | [`design/2026-12-30-pr-quality-metric.md`](design/2026-12-30-pr-quality-metric.md)、`core/pr_quality.py` |
| 反骚扰与记忆 | [`MEMORY_SYSTEM.md`](MEMORY_SYSTEM.md)、`core/pr_memory.py` |
| 沙箱与工作区 | [`SANDBOX_RUNTIME_DESIGN.md`](SANDBOX_RUNTIME_DESIGN.md)、`app/backend/workspace_routes.py` |
| 登录 / 授权 | [`API_REFERENCE.md`](API_REFERENCE.md)、`app/backend/auth.py`、`credentials.py` |
| 生产部署 | [`ops/DEPLOY_LANDUI_001.md`](ops/DEPLOY_LANDUI_001.md) |
