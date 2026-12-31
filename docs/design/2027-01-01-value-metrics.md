# 指标可见化：别再用 prs_created 当成绩

**日期：** 2027-01-01
**状态：** 已生效（`src/web3_typo_hunter/core/value_metrics.py` + autopilot 汇报 + `metrics` CLI）

## 为什么

历史上 autopilot 的汇报只有一个数字：`prs_created`。它回答的是"提了几条"，不回答
"有没有人要"。2026 年那批 46 条模板 PR 关掉 40 条、36 条连评论都没留下，报表却一直显示
"在产出"。**只报提交量的系统，会把骚扰当成业绩。**

按 [核心指标文档 §2.2](2026-12-30-pr-quality-metric.md) 的口径，现在汇报这几项：

| 指标 | 定义 | 取值 |
| --- | --- | --- |
| 合并率 | merged / 已终结（merged + rejected + blocked） | 0~100%，无样本时 `—` |
| 维护者负反馈率 | 被拒且带评论 / 已终结 | 静默关闭单独计数 |
| 静默关闭率 | 被拒且零评论 / 已终结 | 越高说明文案越没人看 |
| 平均改动文件数 | 有 `files_changed` 的 PR 的均值 | 历史基线 1 |
| 重复提交组数 | 同一 (repo, 文件, 错词) 出现多次的组数 | 必须为 0 |
| 过闸 / 被挡 | 一轮里 `check_candidate` 通过数、拒绝数及 code 分布 | 每轮 autopilot |
| 预计体量 | 通过闸门的候选 `changed_lines` 合计 | 每轮 autopilot |

## 口径（重要，防止自欺）

1. **合并率的分母是"已终结"**，不是全部提交。还在评审的 PR 结果未知，混进分母会让合并率
   随提交量被稀释——多提几条看起来就像变好了。待评审的 PR 单列 `pending`。
2. **没有样本返回 `None`，不返回 0%。** 没有数据 ≠ 零合并率，`format_report` 会显示
   `—（无已终结样本）`。
3. **同一 PR 的多行先归并。** 账本是追加写的，一次提交 `created`、之后回查写 `merged` /
   `rejected`。聚合时按 PR 地址（无地址时按 repo/path/typo/时间）归并成一条，状态取
   `blocked > rejected > merged > created/open` 里最重的；`comments`、`files_changed` 取最大值，
   避免后来的状态行把体量清零。
4. **体量只看能得到的事实。** 账本没有 `typos_fixed` 字段，所以不估、不猜，只用
   `files_changed`。
5. **维护者负反馈只算带评论的被拒。** 静默关闭也是拒绝，但拿不到原因、无法据此改文案，
   单列为"静默关闭率"。

## 怎么用

```bash
# 最近 90 天（默认）
venv311/bin/python -m src.scripts.web3_typo_hunter_cli metrics

# 全量
venv311/bin/python -m src.scripts.web3_typo_hunter_cli metrics --days 0

# 机器可读
venv311/bin/python -m src.scripts.web3_typo_hunter_cli metrics --json
```

autopilot 每轮日志：

```
autopilot 第 391 轮完成：候选 3 / 过闸 2 / 被挡 4（too_small=3、foreign_repo=1）/ PR 1
```

`data/autopilot_state.json` 的 `result.gates` 里同样保留这四个数字，接口
`run_autopilot(...)["gates"]` 也带出去，前端与报告可以直接读。

## 当前真实数字（2027-01-01）

本机 `data/pr_memory.jsonl` 只有 2 行（同一个 PR 的 created + rejected），旧账本 1 行
`kind=rejected`：

```
提交过 PR：2
已终结：2（合并 0 / 被拒 2 / 拉黑 0）
合并率：0.0%
静默关闭率：100.0%
平均改动文件数：1.0
```

这个数字本身不说明策略好坏——样本只有 2 条，且都是 2026-12 那批模板 PR。**回填历史 46 条
PR 的终态是 T4 的工作**，回填后 `metrics` 才会给出有意义的合并率基线。

## 相关

- [核心指标：有价值的 PR](../design/2026-12-30-pr-quality-metric.md) — 指标定义与路线图
- [产品价值与资源浪费审计 2027-01-01](../audits/2027-01-01-product-value.md) — 为什么要收紧
- 代码：`src/web3_typo_hunter/core/value_metrics.py`、
  `src/web3_typo_hunter/core/contribution_orchestrator.py`（`_record_gate`）、
  `src/web3_typo_hunter/core/autopilot_loop.py`（`_gate_line`）
- 测试：`tests/unit/test_value_metrics.py`（13 条）、`tests/unit/test_autopilot.py`（新增 5 条）
