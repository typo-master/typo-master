# 核心指标：有价值的 PR（Valuable PR）

日期：2026-12-30　状态：**已确立为产品唯一核心指标**，后续所有需求都必须回答「它怎么影响这个指标」。

> **口径更正（2027-01-01）**：本文 §1 与 §3.1 里「60 个模板 PR 合并 14、23.3%」是按**标题**匹配得到的，把 2022~2024 年手工提的 PR 也算进了；按**正文含旧模板标记**重取的真实数字是 **46 条、合并 5、合并率 10.9%**，且 40 条被关的 PR 里 **36 条零维护者评论（4 条有评论，原文见新审计 §3.1）**。指标定义（§2）与路线图（§5）不受影响，基线数字请以 [2027-01-01 审计](../audits/2027-01-01-product-value.md) §1/§3 为准。

## 1. 结论（一句话）

产品历史上的 PR **有产出，但价值密度极低**：60 个模板化 PR 合并 14 个（23.3%），2026-10 之后的 46 个只合并 5 个（10.9%），每个 PR 都是 1 文件 1~2 行；41 个被关的 PR 里 37 个无评论直接关闭，其中一次被维护者原话 `Closed yet again and blocked user for a period` 拉黑。
同一套闸门今天复判这 46 个 PR，**46/46 判 `too_small`**——历史合并率是"无闸门 + 每 PR 一行"下的数字，继续沿用只会重复 2026-10 的骚扰。

根因不是「写得不够多」，而是三个结构性缺陷（详见 [审计：PR 产出价值](../audits/2026-12-30-pr-output-value.md)）：

| 根因 | 表现 | 本轮修复 |
|---|---|---|
| 候选面太窄 | `KNOWN_TYPOS` 只有 5 个词，40 个仓扫描只有 2 个能凑够 3 处 | 扩到 36 个确定性错词；真实仓干跑过闸仓 **2 → 26**（min_stars=50） |
| 计数口径错 | 搜索命中的是链接文案 / 图片路径 / 围栏代码，计数却按全文整数算，于是要么虚高过闸、要么改坏示例代码 | 计入/替换统一排除链接文案、裸路径、围栏代码块；5 词口径从「虚假 2 个」变 0 个（那 2 个的命中本来全在代码块里） |
| 选仓靠搜索顺序 | 谁先被搜到就提谁，不看星标/可达处数/查重干净度 | `rank_typo_candidates`：星标 × 处数 × 干净文件，已有开放 PR 的仓垫底 |

## 2. 指标定义

### 2.1 北极星（唯一）

> **合并且被维护者认为有价值的 PR 数 / 提交的 PR 数**，按月滚动统计，按仓库加权（同一仓库同一类修复只算一次）。

"合并"是代理，不完美（有的合并只是旧项目维护者不挑），所以另配两个校正指标。

### 2.2 过程指标（可每日看、可归因）

| 指标 | 定义 | 来源 | 当前基线 |
|---|---|---|---|
| **过闸候选率** | 一轮扫描里过 `check_candidate` 的候选仓数 / 扫描仓数 | `autopilot` 运行记录 + `t4_dryrun.json` | 36 词下 15 选 13 过闸（86.7%）；5 词下 0 |
| **查重干净率** | 过闸后被 `should_skip_repo` + closed/open PR 查重挡掉的比例 | `pr_memory.jsonl` + 干跑 dedup 字段 | 本轮 15 选 2 被挡（13.3%） |
| **平均体量** | 每个 PR 的 `typos_fixed` / `files_changed` / `changed_lines` | PR 记账 | 历史 1 文件 1~2 行；本轮候选 2~7 处、单文件为主 |
| **维护者负反馈率** | 被关且带评论/被 block 的比例 | `refresh_pr_states` + `refresh_rejection_reasons` | 历史 41 个被关里 4 个有评论，1 个被 block |
| **重复提交数** | 同一 (repo, 文件, 错词) 被提交多次的次数 | `pr_memory` 查重 | 历史 8 组（全部被关） |

### 2.3 反指标（必须为零）

- 同一 (repo, 文件, 错词) 在 90 天内提交两次；
- 被维护者显式拉黑/要求停止后仍有新提交（`repo_blocklist` + `pr_memory` 双拦截）；
- 改动落在 URL、链接文案、图片路径、围栏代码块、版本/锁文件上；
- 文案含 AI/模板标记（`templated_copy`）。

## 3. 当前基线数字（2026-12-30 实测）

### 3.1 历史与闸门复判

| 指标 | 数值 | 证据 |
|---|---|---|
| 产品模板 PR 总数 | 60 | 审计 §1 |
| 合并 | 14（23.3%）；2026-10 起 46 个只合并 5（10.9%） | 审计 §1 |
| 用今日闸门复判 46 个 | **46/46 `too_small`**，合并的 5 个也过不了 | 审计 §3 |
| 被关 PR 里有维护者评论的 | 4/41；其中 1 次 `blocked user for a period` | 审计 §2 |

### 3.2 扩词前后候选量（真实仓干跑，`sessions/…/t3_dryrun.json`）

| 口径 | 过闸仓库数（≥3 处，或 ≥500★ 且 ≥2 处） |
|---|---|
| 审计基线：5 词、朴素计数（全文命中即算） | 2（`kaosat-dev/Blenvy` 854★ 10 处、`super-easy-forms` 160★ 3 处） |
| 5 词、产品现行计数（排除链接文案/裸路径/围栏代码） | **0**——那 2 个仓的命中几乎全落在围栏代码块与链接文案里（`trello-archive/scientist` 的 3 处 `occured` 在 `error("An error occured!")` 示例里） |
| 36 词、产品现行计数，min_stars=50 | **26** |
| 36 词、产品现行计数，min_stars=100 | **24** |

### 3.3 端到端干跑（`sessions/…/t4_candidates.md`，未提交任何 PR）

15 个候选仓走完整链路（查重 → 收集修复 → 真实 diff 过闸）：**13 个 pass**，另 2 个分别被 `open_covered`（别人已有覆盖同文件同错词的开放 PR）与 `suspicious_target`（改动行含 URL）正确拦下。典型：

| 仓库 | 星标 | 处数 | 文件 |
|---|---|---|---|
| SecurityFTW/cs-suite | 1172 | 3 | `README.md` L60/61/158 `enviroment→environment` |
| thomwolf/Magic-Sand | 1021 | 3 | `README.md` L54/59/62 `succesful→successful` |
| kmhmubin/Face-Recognition-Attendance-System | 587 | 7 | `README.md` 7 处 `enviroment` |
| maptalks/maptalks.three | 652 | 5 | `API.md` 5 处 `seperated` |

这就是"有价值的 PR"的样子：**星标中上、同词贯穿多个正文位置、查重干净、文案语言跟随仓库**。与历史 1 文件 1~2 行的形态有本质差别。

## 4. 度量口径（怎么算，防止自欺）

1. **"过闸"只认闸门**：任何"候选"必须先过 `check_candidate(repo_gate=True)` 并合并 `check_file_diff` 的 suspicious 判定——干跑脚本必须与 `submit_multiple_fixes` 走同一口径（`t4_dryrun.py` 就是这么写的），否则会把"改到 URL 行"的仓误报成可提。
2. **"干净"只认三查**：`should_skip_repo`（拉黑/冷却/堆积）+ 本账号开放 PR + 已关闭/别人开放 PR 对同一 (文件, 错词) 的覆盖，三查全过才算干净。
3. **"有价值"看维护者**：合并率按月滚动；`refresh_rejection_reasons` 拉到的负反馈单独计数；被 block 一次即该仓库永久拉黑。
4. **干跑与上线同构**：`create_pr=False` 时只看拉黑/冷却（`should_skip_repo` 的既有语义），写操作全部打桩或只读，**没有用户明确授权绝不真实提交**。
5. **不重复烧配额**：code search 10 次/分钟，干跑结果落检查点（`t3_search_hits.json`/`t3_counts.json`），复跑不再搜索。

## 5. 提升路线图

### 已完成（2026-12-30）

- **T1** 反骚扰 / 查重固化进 `check_candidate`（`repo_gate=True` 拉黑/冷却/堆积三码），`value_score` A/B/C 分级，2 处 + ≥500★ 替代通道。
- **T3** `KNOWN_TYPOS` 5 → 36 词；计数与替换统一排除链接文案/裸路径/围栏代码；`rank_typo_candidates` 价值排序；四段漏斗（全球搜索 → 仓内计数 → 价值排序 → 查重+收集），`files_error` 不再整仓丢弃。
- **T4** 端到端干跑 15 选 13 过闸，每候选记录 closed/open/should_skip 三查。

### 下一阶段（按收益排序）

1. **恢复 autopilot 定时运行并回填 `pr_memory`**：目前进程自 2026-11-12 stopped，要先把历史 60 个 PR 的合并/关闭结果回填，反骚扰闸门才真正生效；恢复后每轮输出 3.2 的过程指标而非只报 `prs_created`。
2. **多文件聚合优先**：现在 13 个过闸候选里大多数仍是单文件 2~7 处；把"同仓同错词跨文件"的聚合（如 Blenvy 形态）作为首选形态，单文件候选排在最后。
3. **错词表继续扩但有守卫**：下一步扩到 60~100 词时，新词必须先过 `t3_dryrun.py` 的守卫回归——2026-12-30 实测 10/36 个词的首批命中是项目名/图片名/变量名，不加守卫会立刻产出垃圾 PR。
4. **PR 文案学习**：把合并/被拒的标题 + 维护者评论喂给 `PRContentWriter`（`pr_memory` 已存），让"为什么这单没被关"变成可复制的文案风格。
5. **候选质量到合并率的闭环**：每轮记录"候选 → 过闸 → 提交 → 合并/关闭"，月度对照 §3.1 的基线；合并率连续两月不升就回滚最近一个扩词/放宽改动（宁可少提，不可再骚扰）。

## 6. 后续需求约定（写进 CLAUDE.md，本节是它的详细版）

1. **每一条新需求必须先写一句对核心指标的预期影响**：预计提升哪一项过程指标、为什么、怎么验证（干跑 / 单测 / 上线后 KPI）。写不出影响的需求先做调研。
2. **默认不增加提交量**：任何"提更多 PR"的改动（扩词、放宽阈值、增加扫描频率）都必须同时给出"质量不降"的证据（过闸率、查重干净率、历史回判不恶化）。
3. **反骚扰是硬约束**：拉黑、冷却、堆积上限、同一 (文件, 错词) 去重，任何新增提交路径都必须经过 `check_candidate(repo_gate=True)` 或 `should_skip_repo`，绕过即视为缺陷。
4. **干跑优先**：改动候选生成 / 排序 / 闸门的，必须先在真实仓干跑（`t3_dryrun.py` / `t4_dryrun.py` 模式），有数字对比再谈上线；真实提交需用户明确授权。
5. **指标进汇报**：autopilot 每轮/每个验收报告都带 §2.2 的过程指标，而不是只说"跑了"。

## 7. 相关文档

- [审计：PR 产出价值 2026-12-30](../audits/2026-12-30-pr-output-value.md) — 历史 60 个 PR 的合并率、维护者原话、46/46 复判
- 过程产物：`.vibe-anchor/goal/sessions/c49bf7c3-70b3-42ab-bec5-05528b1cd517/`
  - `t3-plan.md` / `t3-implement.md` / `t3_dryrun.py` / `t3_dryrun.json`
  - `t4_dryrun.py` / `t4_candidates.md` / `t4_dryrun.json`
- 代码：
  - `src/web3_typo_hunter/core/pr_quality.py` — 闸门、`value_score`、`rank_typo_candidates`、`meets_bundle_threshold`
  - `src/web3_typo_hunter/core/contribution_orchestrator.py` — `KNOWN_TYPOS`、四段漏斗、计数/替换守卫
  - `src/web3_typo_hunter/core/pr_memory.py` — `should_skip_repo`、`refresh_pr_states`、`refresh_rejection_reasons`
