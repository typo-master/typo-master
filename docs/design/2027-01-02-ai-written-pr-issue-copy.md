# PR / issue 文案由 AI 现场编写：模板下线、证据化兜底与相似度闸门

> 2027-01-02 · 对应 goal `prissueprailow-6b3803` 的 T1~T5
> 核心指标预期影响：**提升「合并且被维护者认为有价值的 PR」分母里的合并率**
> ——2027-01-01 审计已实证，旧模板 PR 46 条只合并 5 条（10.9%），40 条被关里
> 36 条**静默关闭**。维护者没兴趣读一份一眼就是批量生成的说明，而说明正是
> PR 除了 diff 之外唯一的信息载体。

## 1. 问题：三条路径都在产固定模板

产品里「PR 正文」原本不是一条路，是四条：

| 路径 | 现状 | 处置 |
| --- | --- | --- |
| `PRContentWriter.generate()` | 已经是 LLM 现场写 + 兜底 | 保留，补证据化兜底 |
| `processor/pr_creator.py` | `PR_TEMPLATE.format(...)` 直接拼 | T1 改走 PRContentWriter |
| `pr_submitter.build_typo_pr_body` 等 3 个方法 | 拼 `PR_TEMPLATE`，**全仓零调用** | T1 删除（死代码） |
| `config/settings.py: PR_TEMPLATE` | 「祝项目越来越好！」的源头 | T1 删除 |

关键词黑名单（`_BAD_COPY_MARKERS`）只能抓固定字符串。真正的难挡形态是
**换皮模板**：句子逐个换同义词、段落顺序与收尾一句不变。「修复拼写错误」→
「修正拼写问题」，「祝项目越来越好」→「愿项目越来越好」，关键词一个都命中不了。

## 2. T1：固定模板物理下线（已落地）

- `config/settings.py` 的 `PR_TEMPLATE` 常量删除；`pr_submitter` 三个零调用方法删除；
  `processor/pr_creator.py` 的文案改由 `PRContentWriter` 生成。
- LLM **只由构造参数注入**（`controller.py` 注入 `load_default_llm()`）。pr_creator
  自己不去 `load_default_llm()`：那会让单测真的连上 `config.yml` 里的网关并重试 3 次
  （实测一次 136 秒 + 502）。
- LLM 不可用时不会退回模板，而是走 `PRContentWriter._fallback`（见 T2）。
- 单测 `tests/unit/test_pr_copy_single_entry.py` 9 条：settings 无 `PR_TEMPLATE` 属性、
  pr_submitter 无模板正文构造器、三个源文件不含旧模板句式、`src/**/*.py` 无
  `PR_TEMPLATE` 残留、同仓两次不同改动正文互不相同。

## 3. T2：兜底文案按改动现场生成

兜底不再是「一段对谁都适用的话」，而是从改动本身取证：

`_ChangeEvidence`（`core/pr_writer.py`）从入参里取
`path / wrong / right / files / details / context / issue_number / issue_title`，
按 `kind`（typo / typo_batch / issue / docs / bug / translation / issue_fix）分派到
`_fallback_zh` / `_fallback_en`：

- typo：引用**含错词的那一行原句**（`quote()`，最长 220 字），而不是「修复了一些拼写错误」；
- typo_batch：列出全部 `wrong -> right` 对与最多 10 个文件；
- issue：带 issue 号、文件、原句；
- docs：不说「拼写」，说文档哪里不对；
- bug：引旧代码（如裸 `except:`）；
- translation：命名目标语种与新文件名。

**同一仓库第二条 PR 不逐字相同**：`_repo_pr_ordinal()` 读 `pr_memory` 的
`prs_created`，>0 时从 `_EN_CODA` / `_ZH_CODA` 措辞池换一句收尾；首条 PR
不塞任何收尾（新仓第一条不该凭空「感谢」，那正是模板味儿的来源）。

**证据不足就短**：没有任何证据时正文 ≤2 行，不塞通用话术——宁可短，不要虚。

单测 `tests/unit/test_pr_writer_evidence.py` 12 条，逐 kind 断言正文含现场证据。

## 4. T3：闸门加骨架相似度（换词也挡）

`pr_quality` 新增归一化 n-gram 重叠率（Dice）：

- 中文（含中英混排）走**字符 3-gram**，英文走**词 2-gram**；
- 标点、Markdown 标记、大小写全部抹平；
- `copy_similarity(a, b)` 返回 0.0~1.0。

判定分两条线，阈值不同、用途不同：

| 判定 | 对比对象 | 阈值 | 挡什么 |
| --- | --- | --- | --- |
| `template_similarity` | 已知模板池（三条旧产品正文） | **0.30** | 骨架是旧模板 |
| `repeat_of_past_body` | 本仓历史提交正文（最近 5 条） | **0.75** | 本仓又发一份复制品 |

两条都判 `code=templated_copy`，`metrics` 留 `template_similarity` /
`template_similarity_sample` / `repeat_body_similarity`，便于复盘「像在哪」。

### 校准数字（2027-01-02 实测）

| 样本对 | 相似度 |
| --- | --- |
| 旧模板 vs 同结构换词（轻度） | 0.43 |
| 旧模板 vs 同结构换词（更彻底） | 0.53 |
| 旧模板 vs 现场写的中文正文 | 0.00~0.12 |
| 旧模板 vs 现场写的英文正文 | 0.00 |
| 本仓兜底正文 vs 下一条兜底正文（错词不同） | 0.50 |

**为什么必须分两个阈值**：第一次把历史正文直接并进模板池（单阈值 0.30）时，
两条只差错词列表的兜底正文相似度 1.00，把正常候选挡掉了——`test_autopilot`
的 `test_blocked_or_closed_repo_is_skipped_next_run` 与
`test_successive_creates_keep_both_pull_urls` 直接红了。教训写进
`test_pr_template_similarity.py::test_our_own_fallback_copy_does_not_trip_the_repeat_check`。

### 顺带修掉的：闸门单测偷偷连 GitHub

`test_repo_gate_blocks_blacklisted_repo` 单条耗时 **78~80 秒**：`repo_gate=True` 会走
`contributable_repos.check_writable`，真实打 `/user/repos` 翻几十页。加 autouse fixture
设 `TYPOMASTER_WRITABLE_CHECK=1` 后 → **0.51 秒**。

## 5. 数据落账本：`pr_memory` 开始存正文

`PRMemoryEntry.body`（截断到 4000 字，写前 scrub 密钥），`repo_memory()` 返回
`past_bodies`。这是 `repeat_of_past_body` 的数据源，也让后续风格学习有真实样本。
三处 `remember_pr` 调用点（orchestrator ×1、agent ×1）都已把 `pr_body` 传进去。

## 6. T4：issue 文案入口（已落地）

issue 与 PR 是两种文案：PR 写「我改了什么」，issue 写「问题本身」。所以生成器共享
判断、不共享正文骨架。

**生成器**（`src/web3_typo_hunter/core/pr_writer.py`，`IssueContentWriter(PRContentWriter)`）：
- 语言判断、仓库文档、历史战绩样本直接复用父类（`detect_language` / `_repo_docs` /
  `_repo_info` / `_past_pr_feedback` / `_language_ok`），避免两套口径各说各话；
- 独有输入：`problem`（必填）、`evidence`、`files`、`title_hint`、`labels`；
  近期 issue 只作**语气样本**（仅 LLM 可用时读一次，缓存到 `_docs_cache`）；
- system prompt 明确「不要编造复现步骤/版本/日志」「不要提 AI/自动化」「不要加署名」；
- LLM 三轮里任意一轮空标题、空正文、语言不符、或**泛化开头**（`_GENERIC_ISSUE_OPENERS`：
  `we should` / `would be nice` / `i noticed that` / `建议增加` / `希望项目` …）都会重试，
  三轮都不行就走兜底；
- 兜底 `_fallback_issue` 只拼本次证据：问题原文 → `看到的原文：\`…\`` →
  `涉及文件：…` → 按 `_repo_pr_ordinal` 轮换的收尾句；`generated_by` 记 `llm` / `fallback`，
  便于后续统计「AI 真的写上了没有」。

**创建路径**（两条，都返回可读失败原因）：
- `src/web3_typo_hunter/core/github_client.py` 的 `create_issue()`：`POST /repos/{owner}/{repo}/issues`，
  成功带 `html_url` / `number`，失败把 GitHub 原话 + HTTP 状态原样放进 `message`；
- 产品侧 `web3_create_issue` skill（`app/agent/runtime.py` `_execute_web3_skill`）：
  先过 `should_skip_repo`（拉黑/拒绝静默期对 issue 与 PR 一视同仁），缺 `problem` 直接拒绝
  （不花 token、不建克隆），再生成文案并创建；结果带 `title` / `body` / `language` /
  `generated_by` / `steps_executed`；
- `open_create_issue` 曾经是「跑 single_project workflow 提 PR」，现在改接
  `web3_create_issue`，名字和实际动作终于一致；`app/agent/registry.py` 也补上了
  `problem` / `evidence` / `files` / `labels` / `title_hint` 参数声明。
- `src/tools/github_tools.py` 补齐了 `list_issues` / `get_issue` / `create_issue` 三个工具，
  `issue_track` skill 的 `create` 分支由此可以走 `context.call_tool("create_issue")`；
  skill 上下文没有注册该工具时（`SkillContext.tools` 默认为空）自动退回直连 GitHub 客户端，
  保证「从 skill 建 issue」不因缺少工具而死掉。

## 7. T5：干跑对照（已落地）

脚本 `src/scripts/dry_run_copy_compare.py`，离线可重复执行、不触网不出钱：
3 个样例仓（英文 README / 中文 README / 无 README 冷启动）× 6 条样例候选
（typo 与 typo_batch，中英错词都有）→ 每条各出一份旧固定模板正文和一份现场文案
（`PRContentWriter` 关掉 LLM 走兜底，即"AI 不可用时仍按本次改动写"的那条线）→
两边都喂给生产同一套 `pr_quality.check_copy_template`。

```bash
venv311/bin/python src/scripts/dry_run_copy_compare.py   # 账本指向临时目录，不污染本仓
```

实测结果（2027-01-02）：

| 量 | 旧固定模板（原样） | 旧固定模板（去掉固定致谢） | 现场文案 |
| --- | --- | --- | --- |
| 过闸 | 0/6 | 0/6 | 6/6 |
| 与模板池最大相似度 min/median/max | 0.5806 / 0.6452 / 0.9139 | 0.6207 / 0.6897 / 0.8531 | 0.00 / 0.0526 / 0.1429 |
| 互不相同正文 | — | — | 6/6 |

逐条：

| 仓库 | kind | 旧判定 | 旧相似度 | 去致谢判定 | 去致谢相似度 | 新判定 | 新相似度 | 新标题 |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| acme/widget | typo | thanks for the project | 0.6452 | template wording | 0.6897 | pass | 0.0588 | Fix typo: recieve -> receive in README.md |
| acme/widget | typo | thanks for the project | 0.6349 | template wording | 0.6780 | pass | 0.0000 | Fix typo: dependancy -> dependency in docs/install.md |
| acme/widget | typo_batch | thanks for the project | 0.6452 | template wording | 0.6897 | pass | 0.0526 | Fix typos in README.md, docs/install.md |
| acme/xiaogongju | typo | 祝项目越来越好 | 0.9139 | template wording | 0.8531 | pass | — | 修正拼写：安庒 → 安装（README.md） |
| acme/xiaogongju | typo_batch | 祝项目越来越好 | 0.8428 | template wording | 0.7815 | pass | 0.1429 | 修正拼写：docs/quickstart.md、README.md |
| acme/bare | typo | thanks for the project | 0.5806 | template wording | 0.6207 | pass | 0.0000 | Fix typo: installtion -> installation in setup.py |

三点结论：

1. **旧模板两条线都挡得住**。原样命中关键词黑名单；把"祝项目越来越好"/
   "Thanks for the project!" 删掉后关键词全不命中，但骨架相似度 0.62~0.85 仍远高于
   0.30 阈值，被 `template wording` 拦下。说明 T3 的骨架判定不是黑名单的复读机，
   "换个致谢词"混不过去。
2. **阈值两侧都有余量**。模板组最低 0.58，现场组最高 0.14，0.30 落在中间偏模板一侧，
   既不会放过换词模板，也没误杀按现场写的兜底正文（含中文短句 0.14 这条最接近的）。
3. **短正文拿不到分数不等于有风险**。中文单条 `acme/xiaogongju` 的兜底正文只有 29 字，
   低于 `TEMPLATE_SIMILARITY_MIN_CHARS`（40）所以 `template_similarity` 返回 `None`；
   这类正文靠关键词与 `repeat_of_past_body`（同仓复发）兜底，且它本身没有可套的骨架。
   `test_dry_run_copy_compare.py` 把这个例外钉死在用例里，避免以后调阈值时忘了它。

## 验证

```
venv311/bin/python src/scripts/dry_run_copy_compare.py
# 过闸：旧模板原样 0/6 · 旧模板去掉固定致谢 0/6 · 现场文案 6/6

venv311/bin/python -m pytest tests/ -q -m unit --tb=short --ignore=tests/archived
# 804 passed, 276 deselected（基线 741；本轮 +63：T1 9 + T2 12 + T3 10 + T4 24 + T5 8）
```
