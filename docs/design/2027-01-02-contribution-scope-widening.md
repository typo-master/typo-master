# 可贡献仓库的发现与授权范围打通（2027-01-02）

## 对核心指标的预期影响

核心指标是「合并且被维护者认为有价值的 PR / 提交的 PR」。本次改动**不增加提交量**，
目标是提升**过闸候选率**：

- 2027-01-01 的授权判据是「repo owner 名 == 登录名」。真实账号实测有 **3578** 个
  非归档、非 fork、带 `permissions.push` 的仓，而这个判据只能覆盖 **251** 个（**7%**）。
  剩下 93% 的可写仓（自己组织的仓、被邀请 collaborate 的仓）全部被误判成
  `foreign_repo`。
- 上一轮干跑出来的 4 个候选**全部卡在 `foreign_repo`**：发现侧在全球陌生仓里碰运气，
  授权侧只认自己的仓，两头错配，一条都出不了闸。
- 改完之后同一批仓应该从「不可写」变成「可写」，提交前的闸门通过率上升；
  合并不降的证据要靠干跑（本轮未提交任何真实 PR）。

验证方式：`pytest tests/unit/ -m unit`（新增用例钉住判定优先级与拒绝理由），
加上 `contributable-repos` / `contribution-scope` 两个 CLI 的只读实测。

## 诊断：两头都在错

| 侧 | 旧做法 | 问题 |
| --- | --- | --- |
| 授权 | `owner == login` | 真实账号只有 251/3578 = 7% 的可写仓被承认 |
| 发现 | 36 个错词各打一次全球 `search_code` | 命中绝大多数是陌生仓，必然 `foreign_repo`；配额 10 次/分钟，翻几页就耗尽 |

两头叠起来的结果就是「排序再准也没候选能出闸」。

## 授权侧：判 push 权限，不判名字

`src/web3_typo_hunter/core/contributable_repos.py` 的判定顺序（`check_writable`）：

1. **用户级 blocklist 最优先**。可写不等于愿意写：用户明说别碰的仓，即使有 push
   权限也拒绝（离线判据也不例外，避免 opt-in 名单恰好放行一个已拉黑的仓）。
2. **可写清单命中 → 放行**（`via=writable_list`）。清单来自
   `/user/repos?affiliation=owner,organization_member,collaborator&sort=pushed`。
3. **单仓精确复核** `/repos/{owner}/{repo}`，看 `permissions.push`
   （`via=push_permission`）。
4. **确认没有 push 权限 → 拒绝**（`not_writable`）。这是刻意的：2027-01-01 审计里
   46 条模板 PR 只合并 5 条（10.9%），其中 40 条被关里的 36 条维护者一句话没说。
   fork 别人的仓也能提 PR，但那条路会重开这个骚扰路径，**刻意不开**。确需贡献
   陌生仓请显式 opt-in。
5. **清单和权限都查不到 → 退回 opt-in 判据**，`writable_known=False`，
   理由里明写「判定依据不完整，不确定」。

### 为什么清单只放行、不拒绝

`/user/repos` 是分页接口。真实账号 3000+ 仓、按 `pushed` 排序翻页会发生**漂移**：
实测清单只拿到 **3375** 个，而逐页统计的 push 仓是 **3578** 个，并且漏掉过
`cc11001100/typo-master`（自己的仓）。所以：

- 清单命中 → 直接放行（快，省一次 API 调用）。
- 清单未命中 → **绝不判死**，走第 3 步单仓精确复核。

### 离线开关

`TYPOMASTER_WRITABLE_CHECK=1` 关掉整条 push 查询，判定退回 2027-01-01 的 opt-in 口径
（判定码原样沿用 `own_repo` / `opted_in` / `not_opted_in` / `blocked_by_user`，
由 `writable_known=False` 与 `via=optin` 标明「不是基于真实事实」）。
单测与离线环境靠它不触网。

`TYPOMASTER_WRITABLE_REPOS="a/b,c/d"` 可以注入清单（空串表示「已知为空」），
供无 token 的环境把已知可写仓灌进来。

## 发现侧：先扫自己写得动的仓

`src/web3_typo_hunter/core/owned_repo_scan.py` 新增自有仓扫描路径：

- 取 `ranked_writable_repos` 里最值得看的 N 个仓（合并战绩 → 星标 → 近期活跃），
  逐仓拉 `git/trees/{branch}?recursive=1`，只扫文档类文件（README 优先，上限 40 个）。
- 命中已知错词就生成候选，交给与全球搜索**同一套**收尾逻辑
  （`_submit_typo_candidates`：查重 → 同仓聚合 → `meets_bundle_threshold` →
  质量闸门 → 干跑或 `submit_multiple_fixes`）。
- 自有仓一个都没命中时，才回退到原来的全球 `search_code`。

`contribute_known_typos(also_owned=True)` 默认先走自有仓路径。这条路径的价值不在于
「多提 PR」，而在于**提的每一条都真的能提**：仓能写、文件是文档、错词是真的。

## 对外视图

- `contributable_repos.suggested_repos()` → `{source, tiers, count, repos[]}`，
  每个仓带 `stars / merged / rejected / pending`。`source` 为 `disabled` / `error`
  时 `repos` 必为空：调用方要能区分「没有可写仓」和「拿不到清单」。
- `contributable_repos.tiers()` → `{owner, organization_member, collaborator}` 计数，
  说明这份清单是靠什么身份拿到的。
- 后端 `_contributable_table` 改走 `contributable_repos.describe(repo, login=...)`，
  响应里带 `via` / `writable_known` / `writable_source` / `writable_count`，
  一次解释「能不能碰、为什么、依据完不完整」。
- CLI：`contributable-repos [--limit N] [--min-stars N] [--json]` 列出可写仓；
  `contribution-scope --target owner/repo` 改走同一个判定。

## 本轮实测（只读，未提交任何 PR）

`contributable-repos --limit 10`（真实账号、API 清单）：

```
可写清单来源=api，共 3375 个仓（{"owner": 187, "organization_member": 3166, "collaborator": 22}）
wgpsec/AboutSecurity        2036  0 0 0
jsrei/ast-hook-for-js-RE    1904  0 0 0
wgpsec/fofa_viewer          1818  0 0 0
hxsecurity/DongTai          1312  0 0 0
...
```

顺带修掉一个去重缺陷：清单里同一仓会以两种大小写各出现一次
（`jsrei/ast-hook-for-js-RE` 与 `JSREI/ast-hook-for-js-RE`），排序视图里同一个仓
占两行。现在按比对名去重（GitHub 不区分大小写）。

## 遗留风险

- 清单有分页漂移（3375 vs 3578），因此**只用于放行提示**；单仓判定一律走精确复核。
- 大量可写仓是我担任 `organization_member` 的组织仓（3166 个），不代表维护者欢迎
  我们改；质量闸门（体量、查重、30 天冷却、待评审计数）照旧生效，本次没有放宽任何一项。
- 自有仓扫描目前按仓串行、每仓最多 40 个文档；真实干跑还没跑完整 36 词表，
  数字见 `docs/notes/`。
- 本轮**未提交任何真实 PR**，`autopilot` 仍 `autostart: false`。
