# 候选排序接入仓级战绩（2027-01-02）

## 对核心指标的预期影响

**提升哪项过程指标：合并率（分子+1 方向）与维护者负反馈率（分母-1 方向）**，机制是
「把有限的一次提交机会先花在以前真被接受过的仓库上」。

改动前，`rank_typo_candidates` 只看「这个仓现在值不值得提」：星标、可修处数、查重干净的文件数。
它不看「我们在这个仓身上试过什么、结果如何」。结果是同一批候选里，一个曾经被维护者关掉 PR
的仓和一个从没打过交道的仓排在一起，前者照样可能被优先提——等于重复浪费。

**怎么验证：** 单测覆盖抬升/降权两侧、编排层选仓的正负两侧；干跑对比同一批候选的排名变化；
上线后看 `gate-log` 与 `metrics` 里过闸率、合并率是否朝预期走（不承诺提升提交量）。

## 改了什么

1. `pr_memory.outcome_by_repo()`：一次读账本，汇总每个仓的 `{merged, rejected, pending}`。
   `rejected` 含 `blocked`；`pending` 是已提交但还没有终结记录（含 `open`）的条数，
   用来区分「提了没结果」和「提了被拒」——前者不该当负样本。
2. `pr_quality.history_factor(merged, rejected)`：战绩折算成权重。
   - 无战绩 → `1.0`（完全不影响排序）
   - 只有被拒、从没被合并 → `0.60`
   - 合并过且没被拒 → `1.10`，每多一次合并 +0.05，封顶 `1.30`
   - 合并过也被拒过 → 合并权重再减 0.05（文案/位置不对，不是仓不对）
3. `rank_typo_candidates(candidates, *, outcomes=None, auto_history=True)`：
   `score = (星标分 + 处数分 + 干净文件分) * history_factor`，
   排序理由里新增 `merged` / `rejected` / `history_factor`。
   **不传 `outcomes` 且 `auto_history=True` 时自动读账本；显式传 `{}` 等于“没有任何战绩”，
   排序结果与改动前完全一致**，这是干跑对比旧排名的开关。
4. 编排层 `contribute_known_typos`：战绩整批只读一次（不在循环里一仓读一遍整本账）；
   第 3 步选仓的排序键从 `value_score` 改为 `rank_score`。
   > 这一步是必须的：`value_score` 只看这批改动的体量，不含星标也不含战绩。只改排序函数不改
   > 这里的键，战绩偏好会在编排层被丢掉。副作用是本批候选的先后也跟着星标走——两条既有用例
   > 的夹具据此调整，并保留它们原本覆盖的路径。

## 干跑：同一批真实候选，旧排名 vs 新排名

账本是当前仓库里的真实账本（`data/pr_memory.jsonl`，2 条，都是被拒过的仓）：

```json
{"easytarget/esp32-cam-webserver": {"merged": 0, "rejected": 1, "pending": 0},
 "magic-wormhole/magic-wormhole": {"merged": 0, "rejected": 1, "pending": 0}}
```

候选：这两个仓 + 三个真实陌生仓（`SecurityFTW/cs-suite`、`thomwolf/Magic-Sand`、
`kmhmubin/Face-Recognition-Attendance-System`），统一 900 星 / 3 处，只比较排序：

| 仓库 | 旧分 | 新分 | factor | 名次变化 |
| --- | --- | --- | --- | --- |
| easytarget/esp32-cam-webserver | 319.5 | 191.7 | 0.60 | 1 → 4 |
| magic-wormhole/magic-wormhole | 319.5 | 191.7 | 0.60 | 2 → 5 |
| SecurityFTW/cs-suite | 319.5 | 319.5 | 1.00 | 3 → 1 |
| thomwolf/Magic-Sand | 319.5 | 319.5 | 1.00 | 4 → 2 |
| kmhmubin/Face-Recognition-Attendance-System | 319.5 | 319.5 | 1.00 | 5 → 3 |

两个被拒过的仓从并列第一掉到末尾，陌生仓的相对顺序不变（同分保持传入顺序）。

## 权重为什么这么小

降权只有 0.60、抬升最多 1.30，都**小于一个星标量级**：星标从 100 到 1000 是 +80 分，
而被拒降权只是打个六折。单测里专门钉了这条——5000 星被拒过的仓仍然排在 200 星无战绩的仓
前面。理由是战绩只能决定「**同档里先提谁**」，不能变成「只有被合并过的仓才配提」：那样排序会
自我强化，永远在固定的几个仓里打转，而核心指标要的是**更多**仓里被合并且有价值的 PR。

## 已知局限

- 账本只有 2 条真实战绩，`merged` 一侧在真实数据上还没被验证过，只有单测覆盖。
- `pending` 目前只进理由、不参与权重：待评审堆积上限已由 `pr_memory.should_skip_repo`
  在更上游拦住，排序层不必重复做。
- 权重是拍的常数，不是拟合出来的。等账本攒到几十条终结记录，应该用真实 `merged/rejected`
  比例回头校准一次（见设计文档 §5 路线图第 5 条「候选质量→合并率闭环」）。
