# 平台 LLM 的计费入口清点（2026-12-28）

免费额度（[`app/backend/llm_quota.py`](../app/backend/llm_quota.py)）要成立，前提是**每一个会花平台
Key 的入口**都要先过闸门、再按真实用量记账。本文逐条列出入口与现状，作为后续改动的核对表。

规则只有三条：

1. **只有平台凭据花钱**。请求带了完整用户 `llm_config`（BYOK）时，它自己的端点/Key 付费，账本零触碰；
   匿名请求没有可记账的账户，直接拒绝（`llm_credentials.resolve`）。
2. **先放行、后结算**。流式聊天先 `reserve()` 1 token 判断能否开始（耗尽则一个模型调用都不发），
   usage 事件到达后 `settle(total)` 把真实 token 数记入账本。
3. **工具发起的模型调用与聊天同等对待**。聊天里的工具通过 ContextVar 继承本次请求的凭据、闸门、
   记账 sink 和用户；脱离聊天单独执行的技能/规划则显式传入 `llm_user_id` + `quota_storage`。

## 入口清单

| 入口 | 位置 | 是否闸门 | 是否记账 | 说明 |
|---|---|---|---|---|
| 流式聊天 `POST /conversations/{id}/stream` | `app/backend/stream_routes.py` → `TypeAgentRuntime.chat_stream` | ✅ `reserve()` 1 token | ✅ `_meter_usage` → `llm_usage`，`_settle_quota` | 耗尽返回 SSE `{type:"error", code:"llm_quota"}` |
| 非流式聊天 `POST /conversations/{id}/messages` | `app/backend/main.py::send_message` → `TypeAgentRuntime.chat` | ✅ 同上 | ✅ 同上 | 耗尽返回 HTTP 429；用户问题仅在成功后落库 |
| 技能执行 `POST /skills/execute` | `main.py::execute_skill` → `TypeAgentRuntime.execute_skill(llm_user_id, quota_storage)` | ✅ `_tool_llm_gate` | ✅ 服务后 `settle` + `record_llm_usage` | 覆盖 `ask_ai`/`summarize_diff`、自定义 `llm` 执行器、workflow/web3 技能 |
| 自定义技能 `executor.type=llm/prompt` | `runtime._execute_skill_inner` | ✅ 执行体之前 `_tool_llm_gate` | ✅ 交给内部 `chat`（带同一用户/账本） | 不先拒绝等于执行完才发现超额 |
| 目标规划 `POST /agent/goals/plan` | `main.py::plan_github_goal` → `TypeAgentRuntime.plan_github_goal` | ✅ 需登录；`_tool_llm_gate` 在构造 `GoalPlanner` 前 | ✅ 服务后 `settle` + sink | 此前用服务端客户端、无闸门、不记账（已修） |
| 工作流技能 `scan_typo`/`fix_typo`/`create_pr` 等 | `runtime._execute_workflow_skill` | ✅ 整段入口先 `_tool_llm_gate` | PR 文案由 `PRContentWriter` 生成，用量随工作流记录 | 克隆/扫描发生在闸门之后 |
| Web3/蹭 PR 技能 `web3_autopilot` 等 | `runtime._execute_web3_skill` | ✅ 构造 orchestrator 前 | 同上 | 之前 `_llm_client` 取服务端客户端（已改为按请求凭据） |
| MCP 工具 `POST /mcp/servers/{id}/tools/execute` | `main.py::execute_mcp_tool` | ❌ 未过闸门 | ❌ 未记账 | 第三方 MCP 服务用自己的凭据，通常不是平台 Key；见下条"不覆盖原因" |
| 异步工作流 `POST /agent/workflows` | `main.py::run_workflow` → `runtime.run_workflow` | ⚠️ 需登录（匿名 401） | 工作流若用平台客户端调用模型，目前只在 chat 内记账 | 该任务自身的 PR 文案生成需要 LLM；见"遗留" |
| GitHub App/OAuth/凭据类端点 | `app/backend/credentials.py` 等 | 不涉及 LLM | — | 只处理 GitHub 令牌 |

## 不覆盖的原因

- **MCP 工具**：调用的是用户安装的第三方 MCP Server，其模型/服务费用不由本平台承担；平台侧的
  `call_mcp_tool` 本身不触发平台 Key 的完整对话循环。若未来接入平台托管的 MCP，需要补闸门。
- **翻译/文档类技能**：走 `DocumentTranslator`，LLM 不可用时退化为规则模板，不产生平台费用；
  接入 LLM 时沿用 `_llm_client_for_this_request()` 的请求凭据。

## 已知遗留

1. **异步工作流**（`/agent/workflows`）若在 `_llm_client` 可用时生成 PR 文案，其 token 消耗目前
   只在 chat 路径落到 `llm_usage`；工作流路径的记账需要把 `usage_sink` 传递到 workflow 内部的
   `PRContentWriter` 调用点（本轮未改，避免大范围改动）。
2. **工具结算的用量是估算值**：`OpenAICompatibleResponsesClient.generate_text` 不返回用量字段，
   `_ToolLLMGate.settle` 以 `prompt_tokens`（由调用方估算）+ `len(output)//4` 结算；有 `usage`
   字段时优先用真实值。这一估算只会**偏低**，不会让用户少付。

## 端到端验证

一条命令覆盖整条流程，两种模式共用一份清单：

```bash
venv311/bin/python scripts/llm_allowance_e2e.py            # 进程内，约 1 秒，零网络
venv311/bin/python scripts/llm_allowance_e2e.py --json     # 机器可读
TYPOMASTER_E2E_JWT=... venv311/bin/python scripts/llm_allowance_e2e.py \
    --base-url https://typomaster-api.myaigchub.cn         # 对真实实例
```

进程内模式用真实路由、真实 `agent_runtime` 与真实账本代码，只替换 MySQL（换成同样执行
"单条条件 UPDATE" 规则的内存账本）和模型网关（桩流），因此可重复、免费、不依赖网络；
`tests/unit/test_e2e_llm_allowance_flow.py` 把它作为子进程跑一遍并断言全 PASS。
live 模式对真实网关发真实请求；需要控制额度的步骤（4–6）只在实例额度已耗尽时执行，BYOK（7）
需要操作员提供 `TYPOMASTER_E2E_BYOK_*`，否则报 **SKIP**（不是 PASS，报告不会夸大）。

### 真实实例验收时修掉的两个缺陷（2026-12-27）

- **内置 CLI 工具越界**：`build_options` 只列了 MCP 工具却从未禁用内置工具，CLI 子进程还继承了
  服务进程的环境与仓库 `.claude/` 设置，模型真的执行了 `ls`/`grep` 读取服务器工作目录。现以
  `tools=[]` + `setting_sources=[]` + `strict_mcp_config=True` 三重关闭。
- **达到步数上限被当成失败**：CLI 的终态 `ResultMessage` 以 `Reached maximum number of turns`
  报错，JSON 聊天因此对**已经给出的回答**返回 500。现降级为 warning（回答保留），真实 API 错误
  仍是 error；`TypeAgentRuntime.chat` 把 warning 带到响应里。

## 相关文件

- `app/backend/llm_quota.py` — 额度数学 + 闸门适配器
- `app/backend/storage.py` — `llm_quota_ledger` 单条条件 UPDATE
- `app/agent/runtime.py` — ContextVar、`_meter_usage`、`_settle_quota`、`_tool_llm_gate`
- `src/agent_framework/llm_credentials.py` — BYOK vs 平台凭据的唯一决策点
