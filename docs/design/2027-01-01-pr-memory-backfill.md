# PR 记忆回填：让历史提交进入价值指标

2027-01-01 · kind=fix · risk=medium

## 问题

`data/pr_memory.jsonl` 是价值指标（合并率、负反馈率、平均体量）与反骚扰冷却的唯一数据源，
但它只记录**当时被 `remember_pr()` 写下的** PR。`refresh_pr_states()` 回查状态时，
仓库列表又是从「账本里 `status == "created"` 的仓库」里取的：

```python
repos = sorted({
    row.get("repo")
    for row in _read_jsonl(memory_path())
    if row.get("status") == "created"
})
```

于是出现一个不可见的缺口：**一个 PR 只要当初没进记忆账本，就永远查不到它的合并/关闭结果**。

- 它不进价值指标的分母 → 合并率失真（可能其实合并了，却永远显示 0%）；
- 它不进反骚扰判断 → 被关过的仓库不会进 30 天静默期，下一轮照样会被挑中。

历史数据里这种缺口是真实存在的：旧账本 `data/autopilot_pr_history.jsonl` 只存
`repo / path / typo / pr_url`（没有 `status`），`pr_history.collect_saved_pull_requests()`
还能从 `data/*autopilot*.json` 状态文件和 `src/results/*.log` 里捞到 PR 地址，
这些地址过去从来没有被写进记忆账本。

## 做法

### 1. `pr_memory.backfill_from_history(limit=50, root=None)`

把历史来源里的 PR 地址补成 `status="created"` 行，之后就被正常的 `refresh_pr_states()`
接管（查到 merged/closed 时写回终态）。

```python
def backfill_from_history(limit=50, root=None) -> dict:
    """返回 {"found": N, "backfilled": M, "skipped": K, "error": None|str}"""
```

约束：

| 约束 | 为什么 |
| --- | --- |
| `pr_url` 已在记忆账本出现过 → 跳过 | **幂等**：重复运行不会重复写，也不会把 `merged` 覆盖回 `created` |
| 没有合法 PR 地址的行 → 跳过 | 旧账本的 `kind=rejected` 行只有仓库名，不能凭空造 PR |
| 行里没有 `repo` → 从 PR URL 反推 | 日志里常常只捞到地址，丢掉这条等于继续留缺口 |
| 上限 `limit` 默认 50 | 防止一次性写爆账本；超出的计入 `skipped` |
| 只写 `created`，不写终态 | 终态必须由 GitHub 回查得到，否则就是编造数据 |

### 2. autopilot 每轮先回填再回查

`ContributionOrchestrator.run_autopilot(create_pr=True)` 在 `refresh_pr_states()` **之前**
调用回填，让本轮就补上的记录立刻进入回查：

```python
backfilled = backfill_from_history()
if backfilled.get("backfilled"):
    logger.info("PR 记忆回填：新增 %s 条 created 记录（跳过 %s 条）", ...)
```

失败只记 warning，不阻断本轮（回填是尽力而为）。

### 3. CLI：`backfill-prs`

```
venv311/bin/python -m src.scripts.web3_typo_hunter_cli backfill-prs [--limit N]
```

幂等验证（同一份数据连跑两次）：

```
PR 记忆回填: {"found": 1, "backfilled": 0, "skipped": 1, "error": null}
PR 记忆回填: {"found": 1, "backfilled": 0, "skipped": 1, "error": null}
```

本机真实数据：唯一一条历史 PR（`easytarget/esp32-cam-webserver#334`）早已在账本里，
所以 `backfilled=0`；`metrics` 输出仍是「提交过 PR：2 / 已终结：2 / 合并率 0.0%」。
新缺口（第一次跑回填的环境）会出现 `backfilled>0`，随后被回查更新为终态。

## 已知边角

- **旧账本搜索的两个路径**：`collect_saved_pull_requests()` 同时读模块级
  `pr_history.LEDGER_PATH` 和 `root/data/autopilot_pr_history.jsonl`。测试里把两者都指向
  临时目录，否则会读到真实项目数据、把测试写脏。
- **`recorded_at` 是回填当下**：因此 `prs_created_today()` 会把回填当天算进「今天的提交」。
  当天回填量大于 `limit` 时才会影响每日预算，正常使用不会触发；真要更精确可以把时间戳
  传给回填，现在没做，因为历史行本来就没有可靠时间。
- **`source` 字段**：`collect_saved_pull_requests()` 现在给每行标真实来源路径
  （`data/autopilot_pr_history.jsonl` / `data/xxx_autopilot_state.json` / `src/results/*.log`），
  便于排查某个 PR 地址是从哪儿捞到的。

## 验证

```bash
venv311/bin/python -m pytest tests/unit/test_pr_memory.py -q     # 20 passed
venv311/bin/python -m pytest tests/ -q -m 'unit' --tb=short --ignore=tests/archived
```

新增 6 条用例覆盖：从旧账本回填、幂等、不覆盖已知终态、无 repo 时从 URL 反推、
无合法地址的行不生成记录、`limit` 上限。
