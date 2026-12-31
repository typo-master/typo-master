# 功能清单（FEATURES）

> 按实际代码核对：2027-01-01。这份文件回答"产品到底能做什么"，
> 以及每一项的**边界**（什么情况下它不会做、甚至会被拒绝）。
>
> 产品唯一的成功标准是**合并且被维护者认为有价值的 PR**。任何"多提 PR"都不是功能，
> 详见 [design/2026-12-30-pr-quality-metric.md](design/2026-12-30-pr-quality-metric.md)。

## 1. 对话式工作台

| 功能 | 怎么用 | 边界 |
|---|---|---|
| AI 对话 | 网页 `/workspace/chat`，自然语言说目标 | 模型自主选工具；不替你决定要不要对外提 PR（那是下面的闸门） |
| 流式输出 | `POST /api/v1/conversations/{id}/stream`（SSE） | 断线后可重连，历史消息落库 |
| 技能执行 | `/workspace/skills`、`POST /api/v1/skills/execute` | 内置技能 + 自定义技能；执行走同一套工具权限 |
| MCP 工具 | `/workspace/mcp`、`/api/v1/mcp/*` | 可安装目录里的 MCP server、探活、执行；**外网 MCP 仍受权限矩阵约束** |
| 触发器 | `/workspace/triggers` | 前端侧的触发规则，不替代 autopilot 的调度 |
| 任务 | `/workspace/tasks` | 异步工作流状态（queued → running → succeeded/failed） |

## 2. 仓库扫描与修复

| 能力 | 实现 | 边界 |
|---|---|---|
| 仓库发现 | `project_discovery_agent` + GitHub 搜索 | 只读；按星标/活跃度排序 |
| 拼写扫描 | `scan_repository` / typo 工作流 | 覆盖代码、注释、文档；先按白名单扩展名 |
| 上下文过滤 | 质量评估阶段 | 过滤误报，宁少改不多改 |
| 自动修复 | `fix_typos` | 同仓**聚合**成一个 PR，而不是一错一 PR |
| Bug / 安全审查 | `run_bug_review`（AST 管线） | 只对**可自动修的行级规则**（如裸 `except:`）出补丁；`eval` / `shell=True` / 硬编码密钥等只报告不改 |
| 文档翻译 | `translator/` | 先识别语言，再翻；结果缓存到 `.translation_cache/` |
| Issue 发现 | `issue_finder/` | 按难度、门槛、历史接受率筛选 |

## 3. 提 PR：能提，但会被拦

这是产品最"值钱"也最容易惹事的一条路径，所以**每一层都能单独拒绝**。

```
候选 → 提交范围闸门 → PR 记忆闸门 → 质量闸门 → 写 GitHub
```

| 闸门 | 判定码 | 什么时候拒绝 |
|---|---|---|
| 提交范围 `contribution_scope` | `not_opted_in` | **默认**：不是自己的仓库、没 opt-in |
| | `blocked_by_user` | 用户在 UI/CLI 里标记过不许碰 |
| PR 记忆 `pr_memory` | `blacklisted` | 维护者拉黑 / 明确要求停止 |
| | `recently_rejected` | 被关过 PR，30 天静默期内 |
| | `too_many_pending` | 同仓还有 ≥2 个待评审 PR |
| | 每日预算 | 全站当日提交数已满 |
| PR 质量 `pr_quality` | `too_small` | typo 处数低于 `pr.min_typos_for_pr`（默认 3） |
| | `low_value_repo` | 星标低于 `pr.min_stars_for_pr`（默认 100） |
| | `suspicious_target` | 锁文件/版本文件/dotfile/URL |
| | `templated_copy` | 标题或正文带模板/AI 标记 |
| | `duplicate` | 同仓同文件同错词已提过 |

放行方式见 [guides/2027-01-01-contribution-scope.md](guides/2027-01-01-contribution-scope.md)。
干跑预检：`check-pr` CLI 或 `check_pr_quality` 工具。

**PR 文案**一律由 `PRContentWriter` 生成（语言跟随仓库、参考已合并/被拒标题），
不用固定模板——固定模板是被维护者点名拒绝的直接原因之一（`does not add value …
account activity farming`）。

## 4. 记忆（产品能"记住"的东西）

| 记忆 | 存哪 | 作用 |
|---|---|---|
| PR 记忆 | `data/pr_memory.jsonl` + 旧账本/日志 | 拉黑、冷却、待评审上限、每日预算、文案正负样本 |
| 仓库进度 | `data/repo_progress.jsonl` | 按 `(repo, kind)` 记 `not_started → analyzed → attempted → pr_open → merged/rejected/skipped` |
| 屏蔽列表 | 用户级 blocklist | **分析前**就跳过：不克隆、不打分、不提 PR |
| 提交范围 | opt-in 账本 + config 白名单 | 默认 fail closed |

价值指标从这些记忆聚合：`metrics` CLI，或 `value_metrics.summarize()`。
口径：合并率分母**只算已终结**的 PR；没有样本时输出 `—`，不是 `0%`。

## 5. 沙箱工作区

| 功能 | 接口 | 说明 |
|---|---|---|
| 上传项目 | `POST /api/v1/workspaces` | 归档解压 + 预算检查（文件数/总大小） |
| 列出 / 查看 / 删除 | `GET/DELETE /api/v1/workspaces[...]` | 产物与运行记录随 workspace 一起删 |
| 运行 | `POST /api/v1/workspaces/{id}/run` | 命令经 `parse_command` 校验后进队列，由 worker 领取执行 |
| 取消 | `POST /api/v1/workspaces/{id}/cancel` | 只对排队/运行中的作业有效 |
| worker 注册 | `/api/v1/sandbox/runners*`、`/jobs/claim`、`/jobs/{id}/heartbeat`、`/jobs/{id}/result` | 控制面签发、心跳续租、结果回传 |

隔离本身在独立仓库 `agent-sandbox`（bubblewrap / slirp4netns / systemd 加固）。
设计见 [SANDBOX_RUNTIME_DESIGN.md](SANDBOX_RUNTIME_DESIGN.md)，
实测见 [ops/e2e-sandbox-workspace-2026-12-30.md](ops/e2e-sandbox-workspace-2026-12-30.md)。

## 6. 账号与额度

| 功能 | 说明 |
|---|---|
| GitHub OAuth 登录 | 只做身份认证 |
| 写授权四选一 | OAuth App / GitHub App（8h 短令牌自动刷新）/ classic PAT / fine-grained PAT |
| 多账号 | 一用户可绑多个 GitHub 账号，激活切换、解绑时撤销授权 |
| PAT 登录 | 无 OAuth App 时的兜底；粘贴后先对 GitHub `/user` 校验再加密落库 |
| 会话 | 短命 access JWT + `/auth/refresh` 静默续期；OAuth `state` 一次性、防重放 |
| 平台 LLM 额度 | 月度账本 + 条件 UPDATE；只对平台 Key 记账，BYOK 不占额度 |
| 环境自检 | `/auth/me`、`/capabilities` 的 `environment_warnings()` |

登录 ≠ 授权：没有可写令牌时，带 `create_pr=true` 的工作流直接 403，不会借用服务器令牌。

## 7. 自动化（autopilot）与它的开关

`ContributionOrchestrator.run_autopilot(kinds=[...])` 支持 `typo, issue, translation, bug, security`。
每轮：回填历史 PR → 回查 PR 终态 → 读被拒 PR 的维护者原话 → 选仓 → 过闸 → 提 PR。

**它现在默认不跑**：

- `ecosystem.config.js` 里 `autostart: false`（注释写明：会每小时 fork 并推分支，必须显式 `pm2 start`）；
- 本机 `pm2 list` 为 stopped，无 crontab、无 systemd timer；
- 汇报已改为过程指标：`候选 X / 过闸 Y / 被挡 Z（codes）/ PR W`，写进 `data/autopilot_state.json` 的 `gates`。

## 8. 明确不算功能（别再往这里加）

- 在陌生仓库提 1~2 行错词 PR：历史实测 46 条 / 合并 5 条（10.9%）/ 36 条静默关闭 / 1 次被拉黑。
- 任何绕开 `check_candidate(repo_gate=True)` 的新提交路径。
- "提更多 PR"式的扩词、放宽阈值、加压频率——除非同时给出质量不降的证据。

## 9. 相关文档

- 核心指标：[design/2026-12-30-pr-quality-metric.md](design/2026-12-30-pr-quality-metric.md)
- 指标口径：[design/2027-01-01-value-metrics.md](design/2027-01-01-value-metrics.md)
- 提交范围：[guides/2027-01-01-contribution-scope.md](guides/2027-01-01-contribution-scope.md)
- 记忆回填：[design/2027-01-01-pr-memory-backfill.md](design/2027-01-01-pr-memory-backfill.md)
- 现状盘点：[PROJECT_STATUS.md](PROJECT_STATUS.md)
- 价值审计：[audits/2027-01-01-product-value.md](audits/2027-01-01-product-value.md)
