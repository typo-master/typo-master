# 提交范围：默认只碰自己的仓库

**日期：** 2027-01-01
**状态：** 已生效（`src/web3_typo_hunter/core/contribution_scope.py` + PR 质量闸门）

## 为什么

`docs/audits/2027-01-01-product-value.md` 把 2026 年那批自动 PR 逐条翻了一遍：

- 46 条旧模板 PR → 合并 5 条（10.9%），关闭 40 条；
- 关闭的 40 条里 **36 条维护者一句话都没留**（静默关闭 = 最省事的拒绝）；
- 有评论的 4 条里，两条是明确的反骚扰表态：
  `Cisco-Talos/clamav#1876`：*“this commit does not add value and I don't want to
  encourage GitHub account activity farming behavior.”*
  `magic-wormhole/magic-wormhole#750`：*“Closed yet again and blocked user for a period.”*

也就是说，「随机挑一个陌生大仓，改 1~2 个错词，fork 提 PR」这条路径**已经被实证为骚扰**。
它消耗的是我们的 GitHub 额度、沙箱容量和别人的时间，产出却接近噪声。

## 现在的规则

任何提交路径（typo / bug / security / issue / 翻译 / agent 工具 / autopilot）在写 GitHub
之前都要过 `check_candidate(repo_gate=True)`，它现在多查一道「我们允不允许碰这个仓库」：

| 情况 | 判定 | 判定码 |
| --- | --- | --- |
| 仓库 owner 就是当前登录账号 | 放行 | `own_repo` |
| 用户级屏蔽（`block-repo`） | 拒绝（优先级最高） | `blocked_by_user` |
| 别人名下 + 已 opt-in / 在 `pr.allowed_external_repos` | 放行 | `opted_in` |
| 别人名下 + 未登记 | **拒绝** | `not_opted_in` |
| 拿不到登录名（无 token / 网络失败） | **拒绝** | `not_opted_in` |
| 维护者拉黑 / 冷却 / 待评审堆积 | 拒绝 | `recently_rejected` / `too_many_pending` |

对外暴露的稳定判定码是 `foreign_repo`（闸门层面），调用方用它做分支，不要匹配文案。

判定失败一律 **fail closed**：名单文件损坏、`/user` 请求失败、token 缺失，都是拒绝而不是放行。
往别人的仓库写东西是不可逆的外向操作，宁可少提一条。

## 怎么放行一个合作仓库

临时（带理由、可带有效期）：

```bash
venv311/bin/python -m src.scripts.web3_typo_hunter_cli optin-repo \
  --target acme/widget --reason "合作仓，README 由我们维护" --days 90
```

永久（写进配置，随部署走）：

```yaml
pr:
  allowed_external_repos:
    - acme/widget      # 单个仓库
    - some-org         # 只写 owner = 放开该账号下全部仓库
```

查看与撤销：

```bash
venv311/bin/python -m src.scripts.web3_typo_hunter_cli optin-repos
venv311/bin/python -m src.scripts.web3_typo_hunter_cli contribution-scope --target acme/widget
venv311/bin/python -m src.scripts.web3_typo_hunter_cli optout-repo --target acme/widget
```

opt-in 账本在 `data/contribution_optin.jsonl`（gitignored，可用
`TYPOMASTER_CONTRIBUTION_OPTIN` 指到别处）。登录名默认按 `GITHUB_TOKEN` / `gh auth token`
解析并缓存一次；离线场景可直接设 `TYPOMASTER_GITHUB_LOGIN`。

## 边界

- 自己的仓库不受影响：只要 owner 等于登录账号就放行，这是用户自己的东西。
- 屏蔽仍然优先：被 `block-repo` 的仓库即便 opt-in 也不提交。
- `repo_gate=False` 的纯静态判定（离线估算改动本身）不掺仓库归属，用于 UI/预演。
- 本规则不改变改动质量门槛（最小 typo 数、星标、diff 体量、文案模板检测），那几道照旧生效。

## 相关

- `docs/audits/2027-01-01-product-value.md` — 结论与数据来源
- `docs/design/2026-12-30-pr-quality-metric.md` — 核心指标口径
- 代码：`src/web3_typo_hunter/core/contribution_scope.py`、`src/web3_typo_hunter/core/pr_quality.py`
- 测试：`tests/unit/test_contribution_scope.py`
