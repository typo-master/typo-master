# 审计：产品到底在给谁提供价值，以及哪些自动运行在浪费资源

日期：2027-01-01　范围：**只读盘点**（本地库 / 生产库 / 生产 nginx 日志 / GitHub 历史 PR / 进程与调度），未对外发任何 PR、未改生产配置。

配套文档：[核心指标：有价值的 PR](../design/2026-12-30-pr-quality-metric.md)、[上一轮审计 2026-12-30](2026-12-30-pr-output-value.md)。

## 结论先行

| 问题 | 答案 |
|---|---|
| 产品现在有多少真实用户在使用 | **0**。本地库 13 个、生产库 6 个账号，19 个里没有一个是真实用户，全部是 e2e / probe / stress 测试账号 |
| 生产入口有没有人访问 | **无法证明也没有反证**——产品 vhost 的访问日志根本没落盘（`access_log off` + `location /` 未配 `access_log`） |
| 自动提 PR 还在跑吗 | **没在跑**。PM2 里 `typomaster-autopilot` 是 stopped，`crontab` 无 typomaster 任务，也没有 systemd timer |
| 历史上产品的 PR 有价值吗 | **几乎没有**。旧模板 PR 实测 **46 条、合并 5 条（10.9%）**，且 5 条合并全发生在 2026-10 同一个月；**被关的 40 条里只有 4 条有维护者评论（36 条静默关闭）**，4 条里的 2 条是明确的拒绝（`does not add value … account activity farming`、`blocked user for a period`） |
| 同一账号真正被合并的 PR 长什么样 | 不一样的东西：**371 个合并 PR 集中落在 44 个 owner**，绝大多数是有实质 diff 的功能/安全/性能修复，不是 1 行错词 |
| 那该收紧还是放大 | **陌生仓的 1~2 行错词 PR 必须默认关停；价值重心挪到「用户自己的仓库 / 合作仓 + 沙箱工作区 + 有实质 diff 的修复」** |

一句话：产品当前不是「价值不够多」，而是**在给没人用的入口做成本几乎为零、价值也为零的自动运行**；唯一被证明有产出的是这个账号在手写/半自动做的实质修复，而那恰恰不是产品现在自动化在做的事。

## 1. 口径更正（重要）

上一轮两份文档里写的「**60 个模板 PR、合并 14、23.3%**」是错的，需要按本节口径读：

| 口径 | 上一轮写法 | 本轮实测（2027-01-01） | 差异原因 |
|---|---|---|---|
| 模板 PR 条数 | 60 | **46** | 旧口径按**标题**匹配（`Fix typo:` / `typo:`），把 2022~2024 年手工提的非模板 PR 也算进去了 |
| 合并数 / 合并率 | 14 / 23.3% | **5 / 10.9%** | 同上；且那 9 个「2022~2024 年合并」根本不是同一个产物路径产出的 |
| 被关 PR 的评论 | 「41 个里 4 个有评论」 | **40 条被关的 PR 里 4 条有评论、36 条静默关闭** | 评论口径没变（都对），只是总数从 41 收到 40 |

本轮采用的识别口径是**PR 正文**含旧模板标记之一（`祝项目越来越好` / `## 修复拼写错误` / `修正文档中的拼写错误` / `Generated with Claude`），比标题匹配更贴近「产品自动生成的 PR」。**46 条逐条复核 2027-01-01**（并发拉 `/issues/{n}/comments`，结果落 `legacy_comments.json`）：有评论的仅 5 条（4 条 closed + 1 条 merged），原文见 §3.1。

> 结果不变但更极端：不论按哪个口径，这批 PR 的合并率都在 **11%~23%** 区间，且**合并全部集中在单个月**——这不是「渐入佳境」，是「一个月侥幸合了几个、之后全灭」。

## 2. 有没有人真的在用（实测）

### 2.1 业务数据库：19 个账号，0 个真实用户

| 库 | 表 | 行数 | 内容 |
|---|---|---|---|
| 本地 `127.0.0.1/typomaster` | `users` | 13 | `octo` / `e2euser` / `CC11001100` / `e2e-gh`×2 / `other-gh` / `e2e-live` / `t2-quota-e2e` / `t2byok`×3 / `quota-e2e`×2 —— 全部 e2e，**无一带 GitHub token** |
| | `conversations` | 15 | 2026-12-27~28 |
| | `conversation_messages` | 28 | 内容为 `e2e 检查：用一句话介绍你自己`、`用自己的 Key` |
| | `workflow_tasks` | 3 | 2026-09-15 succeeded（结果全 0）；2026-10-26 clone 失败；10-26 succeeded（全 0） |
| | `llm_usage` | 9 | **全部 `source=platform`、全部 e2e 用户**，合计 ≈7.3 万 tokens、≈$0.43 |
| | `sandbox_workspaces` | 3 | 全是 `app-e2e-user` 的 `python3 main.py` |
| 生产 `landui-001` | `users` | 6 | `CC11001100` / `CC11001100-shadow-didi` / `cc11001100` / `prod-e2e` / `other`（2026-12-18 e2e 残留）/ `t3quota-c97a09d7` |
| | `conversations` | 26 | |
| | `conversation_messages` | 29 | |
| | `workflow_tasks` | 1 | |
| | `sandbox_workspaces` | 11 | 全是 `prod-e2e-user` / `80975361…` 的 probe / stress，**0 个真实用户项目** |
| | `github_accounts` | 2 | |
| | `llm_usage` | 9 | 3 个用户，≈4.5 万 tokens、≈$0.22 |
| | `llm_quota_ledger` | 3 | |

即：从 2026-09 产品跑起来到现在，**所有真实落库的行为都来自测试脚本**。`llm_usage` 全部落在 `platform` 档（免费额度那档），说明连一次用户自带 Key（BYOK）的调用都没有发生过。

### 2.2 生产 nginx：产品 vhost 的访问日志是空的

landui-001 上 vhost `typomaster.myaigchub.cn`（12443）：

- 静态资源段配了 `access_log off`，`location /` 段**没有配 `access_log`**，于是请求不进默认日志；
- 整份 `/var/log/nginx/access.log`（14 天 rotate）里 **`typomaster.myaigchub.cn` 命中 0 次、`typomaster-api` 命中 0 次**。

同机其他项目日志很热（`/v1/messages` 10920、`/api/v1/admin/upstream-accounts` 10015、`/api/v1/sync/snapshot`、`/api/v1/courses/catalog`、大量 `/local_media/…mp3`），还有全网扫描器路径（`/.env`、`/.git/config`、`boaform/…`）。

**这不是「没人访问」的证据，是「无法观测」的证据**——观测缺口本身是一个缺陷（见 §6）。同一时间的旁证（§2.1 的库）仍然指向「没有真实使用」。

### 2.3 调度：自动提 PR 已经停了

- 本机 `pm2 list`：`typomaster-autopilot` **stopped（↺4）**；`typomaster-backend` / `typomaster-frontend` 本机未启动（本机没在跑产品）。
- `crontab -l` 里**没有 typomaster 任何条目**；也没有 systemd timer。
- `ecosystem.config.js` 里 autopilot 的 `autostart: false`，注释原文：这个进程会每小时新建 fork 并推分支，必须显式 `pm2 start` 才会启动。

即：**今天既没有骚扰、也没有产出**。这是一块暂时关着的水阀，问题是它一开就会重复 2026-10（§3）。

### 2.4 生产沙箱：心跳在跑，业务空转

- worker 每 30~60s 打一次 `POST /api/v1/sandbox/jobs/claim` 与 `/sandbox/runners/hello`（`Python-urllib/3.10`），说明**常驻链路是活的**；
- 但生产库最后一个 workspace 是 2026-12-28 的 `probe-e2e-2 done`，之后再没有真实任务；
- `typomaster.service` MemoryCurrent ≈ **41.9 MB**，机器 7 GiB 内存、磁盘 39G 用 23G（同机还有 k3s 和多个别的项目容器）。沙箱只在有任务时吃资源，空转成本主要是心跳与常驻进程。

## 3. 历史 PR 的真实战绩（46 条逐条核）

识别口径：`author:CC11001100 type:pr -user:CC11001100` 共 **438** 条（2026-02-28 ~ 2026-12-28），其中**正文含旧模板标记的 46 条**，分布在 **38 个仓库**，全部创建于 2026 年；2026-12 起 **0 条**（autopilot 2026-11-12 后再未成功运行）。

对 38 个仓逐仓 `get_own_pull_requests` 回查这 46 条的最终状态：

| 状态 | 条数 | 说明 |
|---|---|---|
| merged | **5** | 全部 2026-10：`Earth-Restored/Solace#47`、`TheSledgeHammer/2.11BSD_X44#7`、`messense/dav-server-rs#75`、`topepo/caret#1540`、`vincent-peugnet/wcms#674` |
| closed | **40** | 34 条 2026-10、6 条 2026-11；**评论：36 条 0 评论（静默关闭）、4 条有评论**（见 §3.1） |
| open | 1 | |

- 合并率 **5/46 = 10.9%**，且**全部集中在 2026-10 一个月**；
- 被关的 40 条里有明显重复提交：`Cisco-Talos/clamav` 同仓同词 `#1876` / `#1882`（7954★）、`Gourieff/sd-webui-reactor-sfw` `#54`/`#55`（311★）、`bpocallaghan/laravel-admin-starter` 三次（349★）、`LethalEthan/Bluetooth-Unlock` `#38`/`#39`；
- 单样本取证：`easytarget/esp32-cam-webserver#334`（2026-10-26 建、2026-11-18 关、`merged:false`、1 文件 +1/−1、**0 评论**），正文原文就是 `## 修复拼写错误 … 祝项目越来越好！ recieve → receive`。

### 3.1 有评论的 5 条（原文取证）

2027-01-01 复拉全 46 条的 `/issues/{n}/comments`（含 `chatgpt-codex-connector[bot]` 这类自动评审机器人）：

| PR | 状态 | 评论者 | 原话（截取） |
|---|---|---|---|
| `vincent-peugnet/wcms#674` | merged | `vincent-peugnet` | `谢谢! I think there is a lot of typos as I'm not a good English speaker. 😅` |
| `Cisco-Talos/clamav#1876` | closed | `val-ms` | `I'm sorry this commit does not add value and I don't want to encourage GitHub account activity farming behavior.` |
| `Cisco-Talos/clamav#1882` | closed | `val-ms` | `No. Same as …/pull/1876` |
| `magic-wormhole/magic-wormhole#750` | closed | `meejah` | `Closed yet again and blocked user for a period. This is not a bug and we don't have the ability to accept non-English PRs` |
| `tech-pw/cryo#296` | closed | `aamir306` | `Thank you for catching this. You were right: the README linked ./AGENTS.md while git tracked the file as agents.md, …`（维护者承认问题真实，但修复已被自己提交，故关闭） |

即：**唯一被接受的评论是「谢谢，我英文确实差」**；两条最重的负反馈直接指向「这个提交不增加价值 / 在刷账号活跃度」和「又被你关掉一次，先把你封一段时间」。这是产品自动提 PR 这条路径上**最有信息量的两个数据点**。

> 这批 PR 的体量全是 **1 文件 1~2 行**，与合不合并无关。合并与否的差别不在「修了多少」，而在**仓与文件选得对不对、维护者愿不愿意为一条错词动一次 CI**。

## 4. 同一账号真正被合并的 PR：不一样的物种

去掉产品模板，`author:CC11001100` 的 438 条里 **merged 371** 条：

| owner | merged PR | owner | merged PR |
|---|---|---|---|
| `selefra` | 50 | `golang-infrastructure` | 27 |
| `storage-lock` | 49 | `fuck-algorithm` | 18 |
| `scagogogo` | 41 | `HXSecurity` | 18 |
| `any-requests` | 37 | `cryptography-research-lab` | 13 |
| `JSREP` | 29 | `cyberspacesec` | 9 |
| `JSREI` | 27 | `vibe-coding-labs` | 8 |

- **44 个 owner 合计 371 条**；其中 ≥2 个 PR 的 owner 贡献 **345 条**，只提过 1 个 PR 的 owner 只有 26 条；
- 最近的合并 PR 标题是 `perf(ipclass)`、`tls:`、`auth:`、`security:` 这类——**有实质 diff 的修复**，不是 1 行 typo；
- `own` 归属（`user:CC11001100`）的 5 条里 merged 3 条（OpenLove、jiaopei-pingtai×2 的 feat PR）。

结论：这个账号真实的产出模式是**「在自己掌控的仓 / 合作方的仓，做有实质内容的修复」**。这与产品自动化的模式「在随机陌生大仓提 1~2 行错词」正好相反——后者的合并率（10.9%）只有前者（371 条里绝大多数落在 44 个熟仓）的零头，而且成本更高（每次都要 fork、推分支、开 PR、等一个人来关门）。

## 5. 价值判断：什么有价值、什么在浪费

| 路径 | 谁在付成本 | 产出了什么 | 判断 |
|---|---|---|---|
| 陌生仓自动 fork + 1~2 行错词 PR（autopilot typo） | GitHub 配额 + 分支/PR 噪音 + 维护者注意力 | 10.9% 合并率、36 条静默关闭（4 条有评论，其中 2 条是明确拒绝）、4 组重复提交、被拉黑 1 次 | **默认关停** |
| 陌生仓 issue/bug 扫描自动提 PR | 同上 | 未测；门槛与风险同属「陌生仓」 | **默认关停，需白名单开** |
| 用户自己的仓库 / 合作仓的实质修复 | LLM token + 沙箱 CPU | 高合并率、维护者接受 | **放大** |
| 沙箱工作区（上传项目 → 隔离执行 → 看输出/产物） | 机器资源（有任务才吃） | 目前只有 e2e 跑过，能力已成型 | **保持可用，等真实用户** |
| 平台 LLM 免费额度（`source=platform`） | token 预算 | 9+9 次调用，全是测试 | **保留，但闸门只对平台 Key 生效（已实现）** |
| 生产 vhost 常驻 + 沙箱 worker 心跳 | 41.9 MB + 心跳 | 0 真实请求（且无法观测） | **保留（成本极低），但先把观测补上** |

## 6. 观测缺口（先补再谈增长）

不补这三项，之后所有「有没有价值」的判断都只能靠猜：

1. **产品 vhost 没有访问日志**——`typomaster.myaigchub.cn` / `typomaster-api` 在 nginx 日志里 0 命中，静态资源 `access_log off`。这是「无法证明有人用」的直接原因。
2. **`workflow_tasks` 没有 `user_id` / `kind` 列**——只有 `task_id`/`status`/`timestamps`/`result_json`/`error_text`，无法按用户、按工作类型统计产出。
3. **`refresh_pr_states` 只回查 `pr_memory` 里 `status=="created"` 的仓库**——而 `data/pr_memory.jsonl` 只有 2 行（同一条 PR 的 created + rejected），所以历史 46 条 PR 的真实 merged/rejected 状态从未进记忆库，`should_skip_repo` 的 30 天冷却对它们完全没生效。（对应 T4）

## 7. 依据与复现

| 结论 | 数据源 / 命令 |
|---|---|
| 模板 PR 46 条、5 合并 / 40 关闭 / 1 开放 | `gh search prs --author CC11001100 type:pr --limit 1000`（438 条）→ 正文匹配旧模板标记 → 逐仓 `GitHubClient.get_own_pull_requests()`，结果落 `.vibe-anchor/goal/sessions/tmp.n1AU4iIOyd/legacy_pr_outcomes.json` |
| 46 条逐条评论取证（4 被关有评论 / 36 静默） | `GET /repos/{owner}/{repo}/issues/{n}/comments?per_page=100` 逐条并发拉取（`urllib` + `gh auth token`，**token 只进请求头、从不打印**），结果落 `.vibe-anchor/goal/sessions/tmp.n1AU4iIOyd/legacy_comments.json`（脚本 `comments_fetch.py` 同目录） |
| merged 371 条 / 44 owner | `gh search prs --author CC11001100 type:pr is:merged` 聚合按 owner 计数 |
| 两库 19 账号 0 真实用户 | 本地 `pymysql` 直连 `127.0.0.1/typomaster`；生产用 `/opt/typomaster/venv-prod/bin/python` + 解析 `deploy/typomaster.env` 的 `MYSQL_*`（**token 从未被打印，只读入变量**） |
| 生产 vhost 0 日志 | `sudo grep -c 'typomaster.myaigchub.cn' /var/log/nginx/access.log*` → 0；vhost 配置里 `access_log off` |
| autopilot 已停 | `pm2 list`（`typomaster-autopilot` stopped ↺4）、`crontab -l`（无条目）、`ecosystem.config.js` 的 `autostart: false` |

## 8. 由这份审计导出的动作

| 动作 | 对应任务 | 状态 |
|---|---|---|
| 陌生仓自动 fork 提 PR 默认关停（本人/白名单除外） | T2 | 待做 |
| 汇报与度量从 `prs_created` 改为合并率 / 体量 / 负反馈 / 成本 | T3 | 待做 |
| 补齐 `pr_memory` 回填，让冷却与拉黑对历史 PR 真正生效 | T4 | 待做 |
| 陈旧文档（`PROJECT_STATUS.md`、`FEATURES.md`）改为现状 | T5 | 待做 |
| 生产 vhost 补 access_log、`workflow_tasks` 加 `user_id/kind` | 未排期 | 需动生产，待用户明确授权 |

## 9. 未验证的假设 / 风险

- 「0 真实用户」是基于**库里的落库数据**与 **nginx 日志缺失**两条；如果将来补上 access_log 发现确有访问而无落库，说明是「访问了但没走登录」的另一类问题（例如只看落地页）。
- 本审计的 GitHub 侧统计依赖 `gh search` 的**最终一致性**，跨月边界可能有 1~2 条出入；46 条已逐条回查状态，误差不在这 46 条上。
- 生产库 `other`（2026-12-18 e2e 残留）与 `t3quota-*` 等账号属测试残留，未清理；清理属改生产数据，需授权。
