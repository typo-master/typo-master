# 候选视图：干跑一眼看到排名变化（2027-01-02）

## 对核心指标的预期影响

**这是一条观测改动，不直接改提交行为**，预期影响是「让合并率相关的排序改动可复核、可回滚」。

`history_factor` 落地后，排序分数变了，但账本里只多出 `history_factor=0.6` 这样的字段；
没人能一眼说出「这批候选里哪个仓因为战绩升了几位、哪个降了几位」。没有这个出口，
下一次想调权重（比如 0.6 是否太狠）就只能靠推理，无法用真实账本做前后对比。视图把
旧排名、新排名、权重和理由并排摆出来，把「要不要上线/要不要回收」变成看数字。

**怎么验证：** 单测覆盖视图结构与降级（账本缺失/损坏）；用仓库现有真实账本跑一遍真实候选，
把升降位次写成本文下面的数字。

## 改了什么

1. `src/web3_typo_hunter/core/candidate_view.py`（新模块，只读）：
   - `build_candidate_view(candidates, outcomes=None)`：同一批候选分别按「不看战绩」和
     「看战绩」排一次，输出每仓的 `rank` / `old_rank` / `delta` / `rank_score` /
     `old_rank_score` / `history_factor` / `merged` / `rejected` / `value_grade`，
     以及汇总 `counts{promoted, demoted, unchanged}` 与 `history_repo_count`。
   - 不传 `outcomes` 时自读账本（与 `rank_typo_candidates` 默认一致）；显式传 `{}` 时
     新旧排名必然一致，是干跑对比的开关。
   - 账本读失败 / 全是坏行 → 按「无战绩」输出，不抛。
   - `format_candidate_view(view)`：文本版，点名升/降位数与权重，运维不用读 JSON。
2. CLI 新增 `candidates` 子命令（`--candidate REPO[:STARS[:TYPOS]]` 可重复、`--json`）。
   不带参数时用内置真实样本（本机账本里被拒过的两个仓 + 三个真实陌生仓）。

## 用真实账本跑出来的排名变化

先按 criterion 2 回填：`venv311/bin/python -m src.scripts.web3_typo_hunter_cli backfill-prs`
→ `{"found": 1, "backfilled": 0, "skipped": 1}`（唯一一条旧账本记录已在记忆中，幂等跳过）。

回填后真实账本（2 条，均为被拒）：
`easytarget/esp32-cam-webserver` 被拒 1、`magic-wormhole/magic-wormhole` 被拒 1。

`venv311/bin/python -m src.scripts.web3_typo_hunter_cli candidates` 的输出：

```
候选视图：5 个候选，升 3 / 降 2 / 不动 0；账本内有战绩的仓 2 个
  #1 SecurityFTW/cs-suite   322.3 → 322.3  权重 1.0（合并 0/被拒 0）  C  升 2 位（旧第 3 名）
  #2 thomwolf/Magic-Sand    322.3 → 322.3  权重 1.0（合并 0/被拒 0）  C  升 2 位（旧第 4 名）
  #3 kmhmubin/Face-Recognition-Attendance-System  322.3 → 322.3  权重 1.0（合并 0/被拒 0）C  升 2 位（旧第 5 名）
  #4 magic-wormhole/magic-wormhole  344.4 → 206.7  权重 0.6（合并 0/被拒 1）  C  降 3 位（旧第 1 名）
  #5 easytarget/esp32-cam-webserver 322.3 → 193.4  权重 0.6（合并 0/被拒 1）  C  降 3 位（旧第 2 名）
```

具体数字：被拒过的两个仓各**降 3 位**（1→4、2→5），分数 344.4→206.7（合并前 star 更高所以基分高）
与 322.3→193.4；三个无战绩仓相对顺序不变，整体**各升 2 位**。与 T11 干跑结论一致，
只是这次是可复跑的一行命令，而不是一次性的脚本。

## 局限

- 真实账本的 `merged` 一侧仍为空，视图能算但这一侧只有单测覆盖。
- 视图不自己发现候选（不做 GitHub 搜索）：它是**给定候选**的对比工具，
  候选来源仍是 autopilot 的代码搜索。要做到「一条命令从头跑到尾」是下一步的事。
