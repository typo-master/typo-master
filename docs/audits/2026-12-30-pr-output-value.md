# 审计：产品最核心交付（有价值的 PR）到底有没有产出

日期：2026-12-30　作者：Typo Master 自动审计（Claude Code）　范围：**只读查历史 + 干跑**，未对外发任何 PR。

> **口径更正（2027-01-01）**：本文 §1 的「产品模板标题 PR 60 个、合并 14、23.3%」是**按标题**匹配的，把 2022~2024 年手工提的非模板 PR 也算了进去。按**PR 正文含旧模板标记**重新识别，真实数字是 **46 条、合并 5、关闭 40、开放 1**，合并率 **10.9%**，且 **40 条被关的 PR 里 4 条有评论、36 条静默关闭**（原文见新审计 §3.1）。以 §1 表格里「2026-10 / 2026-11 两行」为口径的结论（即 46 条 5 合并）不受影响。详见 [2027-01-01 产品价值审计](2027-01-01-product-value.md) §1、§3。

## 结论先行

**有产出，但价值密度极低；并且"能挑出值得提的聚合 PR"这条链路今天才第一次真正跑通。**

| 问题 | 答案 |
|---|---|
| 历史上一共产出了多少 PR | 本账号 `CC11001100` 在 GitHub 上 443 个 PR；其中**产品模板标题**（`Fix typo: …` / `typo: …`）的 60 个 |
| 质量如何 | 60 个合并 14 个（**23.3%**）；2026-10 起的 46 个只合并 5 个（**10.9%**）；每个 PR 体量是 **1 文件、1~2 行** |
| 用今天的质量闸门复判 | 46/46 全部判 `too_small`，**合并的 5 个今天也过不了闸** |
| 维护者怎么看 | 41 个被关的 PR 里 37 个**无评论直接关闭**；有原话的 4 个见下 |
| 今天能不能挑出值得提的 | **能**：`kaosat-dev/Blenvy`（854 星）聚合出 5 文件 7 处修复，过闸、查重干净、文案英文 |
| 为什么产品 UI 里看不到这个 | autopilot 2026-11-12 后再没成功跑过；且聚合路径有个大小写替换 bug 会让候选被丢弃 |

## 1. 现状盘点：提了多少、合了多少

数据源：`gh search prs --author CC11001100`（merged 374 / closed 60 / open 9，共 443）+ `search/issues` q=`author:CC11001100 type:pr`。

产品模板标题 PR，按创建月：

| 创建月 | 创建 | 合并 | 合并率 |
|---|---|---|---|
| 2022-07 | 1 | 0 | 0% |
| 2023-03 | 2 | 2 | 100% |
| 2023-06 | 2 | 1 | 50% |
| 2023-07 | 1 | 1 | 100% |
| 2023-08 | 1 | 1 | 100% |
| 2024-01 | 1 | 1 | 100% |
| 2024-07 | 3 | 1 | 33% |
| 2024-09 | 2 | 2 | 100% |
| 2026-03 | 1 | 0 | 0% |
| **2026-10** | **40** | **5** | **12.5%** |
| **2026-11** | **6** | **0** | **0%** |
| 合计 | 60 | 14 | **23.3%** |

60 个 PR 只覆盖 **52 个 (repo, typo) 对**——8 个是同一仓库同一错词重复提交 2~3 次
（`bpocallaghan/laravel-admin-starter` ×3、`magic-wormhole/magic-wormhole` ×3 等），**全部被关、无一合并**。

单 PR 体量（`gh api repos/{slug}/pulls/{n}`）：

| PR | 状态 | diff |
|---|---|---|
| topepo/caret#1540 | merged | +2 −2, 1 file |
| messense/dav-server-rs#75 | merged | +1 −1, 1 file |
| TheSledgeHammer/2.11BSD_X44#7 | merged | +1 −1, 1 file |
| Earth-Restored/Solace#47 | merged | +1 −1, 1 file |
| vincent-peugnet/wcms#674 | merged | +1 −1, 1 file |
| bpocallaghan/laravel-admin-starter#108 | closed | +2 −2, 1 file |
| Cisco-Talos/clamav#1876 | closed | +2 −2, 1 file |

**合并与被拒的 PR 体量完全相同（1 文件 1~2 行）**——差别不在"修了多少"，而在仓库/文件选择与维护者是否接受这类 PR。

## 2. 被拒理由：维护者原话

对 2026-10 起 41 个被关的模板化 PR 逐个拉 `repos/{slug}/issues/{n}/comments`：
**41 个里只有 4 个有评论，37 个是无评论直接关闭。**

| PR | 维护者原话 |
|---|---|
| `magic-wormhole/magic-wormhole#750` | `Closed yet again and blocked user for a period. This is not a bug and we don't have the ability to accept non-English PRs` |
| `Cisco-Talos/clamav#1876` | `I'm sorry this commit does not add value and I don't want to …` |
| `Cisco-Talos/clamav#1882` | `No. Same as #1876` |
| `tech-pw/cryo#296` | 承认发现真实（README 链接 `./AGENTS.md` 但仓库实际 `agents.md`），但该修复已由维护者自己提交，故关闭 |

无评论关闭 + 重复提交 + magic-wormhole 的 `blocked user for a period` ⇒ 属于**骚扰式提交**。

## 3. 质量度量：用今天的闸门复判历史

`src/web3_typo_hunter/core/pr_quality.py::check_candidate` 对本机配置（`min_typos_for_pr=3`、`min_stars_for_pr=100`）逐条复判 2026-10/11 的 46 个产品 PR：

| 指标 | 数值 |
|---|---|
| 判定码分布 | `too_small` **46/46（100%）** |
| 其中合并的 | 5/46（10.9%） |
| 合并的里有几条今天还过闸 | **0** |
| 被关的里有几条今天会过闸 | **0** |
| `changed_lines` 分布 | 2 行 37 条、4 行 8 条、18 行 1 条 |
| 只改 1 处 typo 的 | 46/46 |
| 星标 <100 的仓库 | 15/46（含 2 个已合并的：60 星的 `TheSledgeHammer`、59 星的 `wcms`） |

样本（全部同一形态 `only N typo fix(es); a PR should bundle at least 3`）：

```
rbhatia46/Data-Science-Interview-Resources#29  stars=3493  +1/-1  too_small
matthew1000/gstreamer-cheat-sheet#15           stars=587   +1/-1  too_small
Gourieff/sd-webui-reactor-sfw#55               stars=310   +1/-1  too_small
```

**结论：闸门若早上线，这 46 个 PR 一个都发不出去。** 历史合并率是在"无闸门 + 每 PR 一行"下拿到的；
闸门上线后同类产出被堵死，而能过闸的聚合形态此前又生成不出来（见 §4）。

## 4. 干跑：今天能不能挑出"值得提"的 PR

### 4.1 候选生成（只读搜索 + 真实文件内容）

对 40 个候选仓逐个按已知错词做 repo 范围搜索并逐行计数（脚本 `review_probe2.py`，结果 `/tmp/review_probe2.json`），达到 3 处阈值的只有 2 个：

| 仓库 | 星标 | 修复处数 | 文件 |
|---|---|---|---|
| `kaosat-dev/Blenvy` | 854 | 10 | 8 个 md（`tools/blenvy/README.md` 3 处等） |
| `super-easy-forms/super-easy-forms` | 160 | 3 | `docs.md` 3 处 `recieve` |

其余 38 个只有 1~2 处，过不了阈值。

### 4.2 可复核候选（Blenvy，**今天可提**）

| 文件 | 行 | 现在 | 修复后 |
|---|---|---|---|
| `tools/blenvy/README.md` | 72 | `… seperate from your game assets` | `… separate from your game assets` |
| `tools/blenvy/README.md` | 73 | `… gltf files seperate` | `… gltf files separate` |
| `tools/blenvy/README.md` | 162 | `… edit a Blueprint in a seperate temprary scene !` | `… a separate temprary scene !` |
| `examples/demo/README.md` | 3 | `each created from a seperate Blend file` | `… from a separate Blend file` |
| `tools/blenvy/README-tech.md` | 8 | `will be exported as **seperate gltf fil…` | `**separate gltf fil…` |
| `RELEASE_NOTES.md` | 32 | `now also got a seperate setting` | `… a separate setting` |
| `TODO.md` | 220 | `keep blueprints seperate from purely mesh gltfs` | `… separate from purely mesh gltfs` |

为什么值得提：854 星活跃仓库、单一错词贯穿 5 个文档文件；聚合后 **5 文件 7 处**、`check_candidate` `ok=True`、文案跟随仓库语言（英文）、标题 `Fix typos in 5 documentation files`。

查重（全部干净，今天可提）：

- `_closed_pr_covers_typo("kaosat-dev","Blenvy","tools/blenvy/README.md","seperate")` → `(False, None)`
- `_list_open_pulls` 6 个开放 PR，`_login_owns_any=False`
- `should_skip_repo("kaosat-dev/Blenvy", create_pr=True)` → `None`；`blocked_reason` → `None`

`super-easy-forms/super-easy-forms`（`docs.md` 269/397/466 三处 `recieve`）虽过闸，但**今天不可提**：
开放 PR #122 `docs: fix typos in docs.md`（作者 `MuhammadArsalanSiddique`）已覆盖同文件同错词，
`_open_pr_covers_typo(..., "docs.md", "recieve")` 返回 `(True, None)`。这正是 2026-10 那批缺的查重。

### 4.3 整条聚合路径实测（写操作打桩，未发 PR）

```
bundled files: 5 | typos_fixed: 7 | threshold: 3
submit: success=true pr_created=true quality_code=null
        pr_title="Fix typos in 5 documentation files"  pr_language=en
        paths=[tools/blenvy/README.md, examples/demo/README.md,
               tools/blenvy/README-tech.md, RELEASE_NOTES.md, TODO.md]
```

**结论：在真实公开仓库上，产品今天能挑出、组装、过闸、查重干净的聚合 PR；只差一份用户明确授权即可真实提交。**

## 5. 根因：为什么产品界面里看不到这些

`data/autopilot_state.json`（run=391，finished_at 1794499374 → 2026-11-12，此后进程 stopped）：

```json
{"candidates":0,"attempted":2,"prs_created":0,
 "attempts":[{"repo":null,"kind":"issue","reason":"no bug issue with an explicit, verified fix"},
             {"repo":"bpocallaghan/laravel-admin-starter","kind":"typo"}]}
```

三个独立原因：

1. **`candidates` 口径错。** `contribution_orchestrator.py` 里 `"candidates": len(ranked)` 只统计 translation 分支的评分仓；typo/issue/bug 走全局搜索、不进 `ranked`，所以 `kinds=["typo","issue"]` 时永远显示 0。
   **已修**：改为按 `attempts` 去重计仓；干跑实测 `kinds=["typo"]` 返回 `candidates:1 attempted:1`（`erluxman/awesomefluttertips`）。
2. **聚合路径的大小写替换 bug。** `_collect_repo_typo_fixes` 计数用 `re.findall(..., IGNORECASE)`、替换 `re.sub` 却没带 `flags`。`Recieve` 被计入 `count` 却替换不动 → `after == before` → 整文件被丢弃。
   实测 `erluxman/awesomefluttertips/page5.md` L174：修复前 **0 文件**，修复后 `[('page5.md', 1)]`。
   **已修**：`_add_file` 内 `re.sub` 补 `flags=re.IGNORECASE`。
3. **低于阈值时账本丢仓库名。** `bpocallaghan/laravel-admin-starter` 的 `TODO.md` 只有 2 处 `seperate`（< 3），代码 `continue` 后函数返回不带 `repo` 的 `no in-threshold typo`，账本记录看起来像"什么都没试"。
   **已修**：返回最后一个被筛掉的候选（`repo/path/typo/stars/reason="only 2 typo fix(es) found; a PR should bundle at least 3"`）。

以上三处改动各配回归测试（`tests/unit/test_autopilot.py`）：大写变体替换、低于阈值带回仓库、candidates 口径由干跑实测佐证。

## 6. 改进项（可执行）

按"立刻能提升价值密度"排序：

1. **扩错词表。** `KNOWN_TYPOS` 只有 5 个词（`recieve/seperate/occured/definately/untill`），40 仓扫描只有 2 个能凑到 3 处，这是产出量的结构性上限。扩到 30~50 个高频错词，或用语言模型在 README/docs 上的拼写检查器（`pyspellchecker`/`codespell` 的词典），把"同仓 ≥3 处"从偶发变成常态。
2. **允许"2 处 + 更高星标"组合。** 当前硬阈值 3 处 / 100 星，把 `super-easy-forms` 这类 160 星 3 处的仓放过了，而 854 星 Blenvy 之外几乎无候选。可考虑 `min_typos=2 && stars>=500` 的替代通道。
3. **把 `should_skip_repo` 固化进 `check_candidate`。** `check_candidate` 里 `duplicate` / `recently_rejected` / `too_many_pending` 三个码定义了却从未使用，查重全靠调用方自觉；任何新调用方绕过就重开刷屏（2026-10 的 8 组重复提交正是这样发生的）。建议在闸门内部直接调用 `pr_memory.should_skip_repo`。
4. **恢复 autopilot 并落记忆。** 2026-11-12 后进程 stopped；`pr_memory` 只记了 60 个里的 2 个，反骚扰闸门事实上没生效。恢复定时运行前，先做一次 `refresh_pr_states` 回填。
5. **补 `RECieve` 型大小写测试。** `_match_typo_case` 只覆盖全大写与首字母大写两分支，混合形态未测。
6. **价值度量进汇报。** 每轮 autopilot 输出应带：候选数、过闸数、预计 diff 体量、合并率（对历史同仓），而不是只报 `prs_created`。

## 7. 验证

- `venv311/bin/python -m pytest tests/unit -q -p no:cacheprovider` → **567 passed in 76.79s**
- `tests/unit/test_pr_quality.py tests/unit/test_autopilot.py tests/unit/test_contribution_orchestrator_text.py` → 66 passed
- 真实仓复核：`erluxman/awesomefluttertips/page5.md` 修复前 0 文件 → 修复后 1 文件 1 处；Blenvy 打桩提交 `ok=True`。

## 8. 未纳入本次提交（重要）

本轮代码修复（`contribution_orchestrator.py` 3 处 + `tests/unit/test_autopilot.py` 2 条回归）只在本机磁盘上，**尚未提交到 GitHub**：`src/web3_typo_hunter/core/` 与 `tests/unit/` 在仓库里仍是 untracked，远端 `contents/src/web3_typo_hunter/core` 只有 `repo_workspace.py`。本审计只提交文档本身。
