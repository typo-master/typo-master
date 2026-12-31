# 文档索引

按类别归档，长期文档只放分类目录，不放 `docs/` 根。旧文档仍平铺在根目录、尚未迁移，链接保原路径。

## design

- [核心指标：有价值的 PR 2026-12-30](design/2026-12-30-pr-quality-metric.md) — 产品唯一核心指标：定义、当前基线（46/46 too_small、扩词后过闸仓 2→26）、度量口径、提升路线图与后续需求约定（历史 PR 口径以 2027-01-01 审计为准：46 条 / 5 合并 / 10.9%）
- [指标可见化 2027-01-01](design/2027-01-01-value-metrics.md) — 从 `prs_created` 改为合并率/负反馈率/静默关闭率/体量/重复提交；合并率分母只算已终结、空样本返回 `—`；`metrics` CLI 与 autopilot `gates` 汇报
- [PR 记忆回填 2027-01-01](design/2027-01-01-pr-memory-backfill.md) — 旧账本/日志里的历史 PR 补进记忆，修复「没进账本就永远查不到合并结果」的缺口；`backfill_from_history` 幂等、autopilot 每轮先回填、`backfill-prs` CLI

（其余设计类文档仍留在根目录，如 `SANDBOX_RUNTIME_DESIGN.md`、`PRD.md`）

## ops

- [沙箱工作区端到端实测 2026-12-30](ops/e2e-sandbox-workspace-2026-12-30.md) — 生产账号真实跑通上传→运行→产出→删除；含 worker transport 读超时、生产日志丢堆栈两个缺陷的修复与复现步骤

## audits

- [PR 产出价值审计 2026-12-30](audits/2026-12-30-pr-output-value.md) — 60 个产品 PR 合并率 23.3%、46/46 过不了质量闸门、Blenvy 聚合候选今天可提；含被拒原话、根因与改进项（**口径已被 2027-01-01 审计更正为 46 条 / 5 合并 / 10.9%**）
- [产品价值与资源浪费审计 2027-01-01](audits/2027-01-01-product-value.md) — 两库 19 账号 0 真实用户、生产 vhost 零访问日志、autopilot 已停无调度、旧模板 PR 实为 46 条、5 合并、36 条静默关闭；含口径更正与「收紧/放大」动作表

（早期审计类文档仍在根目录，如 `SANDBOX_PROTOCOL_AUDIT_2026-12.md`、`SANDBOX_PENTEST_2026-12.md`）

## guides

- [提交范围：默认只碰自己的仓库 2027-01-01](guides/2027-01-01-contribution-scope.md) — 陌生仓默认拒绝、判定码与优先级、opt-in 与 `pr.allowed_external_repos` 放行方式、CLI 用法与 fail-closed 边界

（其余使用/部署指南暂时在根目录，如 `DEPLOY_LANDUI_001.md`、`AGENT_USAGE_GUIDE.md`）

## notes

（暂无）

## archive

（暂无）

## 根目录（待迁移）

这批是早期的平铺文档，链接仍按原路径。**先读这两份，它们已经是现状**：
[PROJECT_STATUS.md](PROJECT_STATUS.md)（项目现状）、[FEATURES.md](FEATURES.md)（功能清单与闸门边界）。

其余：`AGENT_ARCHITECTURE.md`、`AGENT_WORKFLOW.md`、`AGENT_USAGE_GUIDE.md`、`API_REFERENCE.md`、
`BWRAP_UPGRADE_2026-12.md`、`CHANGELOG.md`、`LLM_*.md`、`MEMORY_*.md`、`REFACTORING_SUMMARY.md`、
`SANDBOX_*.md`、`SKILLS.md`、`TODO.md`、`TOOL_API.md`、`USER_GUIDE.md`、`fork-cleanup/`、
`phase1-flow-picture.md`、`saved-pr-history.md`、`superpowers/`
