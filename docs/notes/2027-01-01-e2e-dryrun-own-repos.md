# 本人仓端到端实测：错词 + 死链（2027-01-01）

本文件只记录**实测输出**，不含估算。跑法见文末「复现」，产物在
`.vibe-anchor/goal/sessions/c49bf7c3-70b3-42ab-bec5-05528b1cd517/t3_e2e_result.json`（过程产物，不入库）。

## 1. 错词链路

口径与产品一致：用 `ContributionOrchestrator.KNOWN_TYPOS`，计数走
`_count_typos_in_files` 的同款规则（跳过围栏代码块、跳过链接文案与类路径命中），
再喂给 `pr_quality.check_candidate` 看闸门。

### 1.1 本仓库（`typo-master/typo-master`）

| 指标 | 数值 |
|---|---|
| 扫描 Markdown（`git ls-files`，即远端可见） | 51 |
| 有命中的文件 | 3 |
| 去重后命中处数 | 20 |

命中分布：

- `docs/audits/2026-12-30-pr-output-value.md`：`recieve` 5、`seperate` 8
- `docs/audits/2027-01-01-product-value.md`：`recieve` 1
- `docs/design/2026-12-30-pr-quality-metric.md`：`occured` 2、`enviroment` 2、`seperated` 1、`succesful` 1

闸门判定：`foreign_repo`（`ok=false`）。两条理由：

1. `typo-master/typo-master` 是组织仓，当前登录身份 `cc11001100` 不在允许列表里，
   `contribution_scope` 给的是 `not_opted_in`；
2. 该仓 0 star，低于 `pr.min_stars_for_pr`（100）。

这是**刻意的语义**：`own_repo` 只认「登录账号本人名下的仓库」。产品对组织仓不自动
放行，需要 opt-in——否则「本人仓」这个豁免会被组织仓无限放大。

### 1.2 审计里出现过的三个真实仓（复算历史数字）

用 `gh api ... -H 'Accept: application/vnd.github.raw'` 拉当前 README 原文件，同一套计数规则：

| 仓库 | star | 文件 | 命中 | 闸门 |
|---|---|---|---|---|
| `SecurityFTW/cs-suite` | 1172 | `README.md` | 3（`enviroment`×3） | `foreign_repo` |
| `thomwolf/Magic-Sand` | 1021 | `README.md` | 3（`succesful`×3） | `foreign_repo` |
| `kmhmubin/Face-Recognition-Attendance-System` | 587 | `README.md` | 7（`enviroment`×7） | `foreign_repo` |

三仓处数都与 `docs/design/2026-12-30-pr-quality-metric.md` 记的 3/3/7 一致——计数规则没漂。
星标也都够，唯一挡住的是 2027-01-01 新加的提交范围闸门（未 opt-in 的陌生仓默认拒绝），
正是 `docs/guides/2027-01-01-contribution-scope.md` 想要的行为：**宁可少提，不可骚扰**。

### 1.3 是否落盘

- **PR 记忆库未新增条目**：三仓都停在闸门之前，没有调用 `submit_multiple_fixes`，
  `data/pr_memory.jsonl` 仍是 2 行（本轮前后一致）。
- **进度账本**：本仓库这条是本地扫描（`git ls-files` + 直接读盘），不经过
  `record_progress`，所以 `data/repo_progress.jsonl` 也没有新增。
- 结论：闸门「不许放行」在工作，且它挡在写账本之前，不会留下「试过」的噪声记录。

## 2. 死链链路

判定规则（`src/web3_typo_hunter/core/dead_links.py`）：外链不判、围栏代码块里的示例路径不判、
图片不算文本断链、越界路径（`../../..`）标 `escapes_root` 判死但不跟随；锚点按 GitHub
slug 规则比对（**不合并连续连字符**，`Installation & Quick Start` → `installation--quick-start`）。

### 2.1 本仓库

| 指标 | 数值 |
|---|---|
| 判定 Markdown | 51 |
| 断链 | 0 |

修复前有 1 条真断链：`docs/PROJECT_STATUS.md:96 -> docs/DEPLOY_LANDUI_001.md`——
该文件当时只在本地、未 commit，远端 404。已把它移进 `docs/ops/` 并入库
（顺带让 `docs/README.md` 的 ops 分类多一条索引），引用改指向 `ops/DEPLOY_LANDUI_001.md`，
复扫 0 断链。

### 2.2 真仓 `todo-for-ai/todo-for-ai`（CLI 输出，逐条核实过）

```
死链检查 todo-for-ai@main：判定 40 个 Markdown，6 条死链，0 个文件读不到
  README.md:514 -> .gitignore-quickref.md (does not exist)
  README.md:515 -> .gitignore-improvements.md (does not exist)
  docs/FAQ.md:51 -> docs/README.md#installation--quick-start (no such heading)
  docs/FAQ.md:72 -> docs/docs/USER_GUIDE.md (does not exist)
  docs/agent-runtime/websocket-protocol.md:288 -> agent-runtime/README.md (does not exist)
  docs/agent-runtime/websocket-protocol.md:289 -> docs/api/README.md (does not exist)
```

6 条全部为真：仓库里只有 `.gitignore` 与 `scripts/verify-gitignore.sh`（前两个 `.md` 从未存在）；
`docs/README.md` 的实际标题只有「docs 索引 / 索引目录 / 根目录存量文档」（第 3 条锚点对不上）；
`docs/USER_GUIDE.md` 存在但原文多写了一层 `docs/`（第 4 条）；`docs/agent-runtime/README.md` 存在，
相对路径少写了 `docs/`（第 5 条）；第 6 条仓库里没有 `docs/api/` 目录。

其它真仓复扫：`vibe-coding-labs/vibe-goal` 6 个 Markdown / 0；`wgpsec/AboutSecurity` 2 / 0；
`JSREI/js-script-hook` 4 / 0（此仓曾因把 `README.assets/*.png` 当 Markdown 扫出垃圾命中，
已修）；`cyberspacesec/har-skills`、`scagogogo/cwe-skills`、`JSREI/crawler-js-hook-framework-public`、
`wgpsec/fofa_viewer` 均为 0。

## 3. 复现

```bash
# 两条链路一次跑完（不联网写操作，只读）
venv311/bin/python .vibe-anchor/goal/sessions/c49bf7c3-70b3-42ab-bec5-05528b1cd517/t3_e2e_dryrun.py

# 只跑远端死链
venv311/bin/python src/scripts/web3_typo_hunter_cli.py dead-links --repo todo-for-ai/todo-for-ai --limit 40
```
