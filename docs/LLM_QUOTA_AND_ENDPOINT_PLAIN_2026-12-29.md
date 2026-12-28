# 白话版：我们连的是哪个大模型地址？额度怎么算？（2026-12-29）

这篇不带术语，回答三个问题：**我们的大模型到底连的是哪个地址、真的能通吗**；**新用户进来有多少免费额度、怎么扣、扣完会怎样**；**额度用完了怎么继续用（自己带 Key，三步）**。
每条结论都跟着一条能自己敲的命令或一个真实数字，想核对直接照着跑。

## 一、连的是哪个地址？——是，就是 `https://claude-api.myaigchub.cn/v1`

### 线上（生产服务器 landui-001）

- 产品聊天用的地址是 `https://claude-api.myaigchub.cn/v1`，模型 `deepseek-v4.1-flash`。
  这个值写在服务器的 `/opt/typomaster/deploy/typomaster.env` 里（`TYPOMASTER_PLATFORM_LLM_BASE_URL`），不是代码里随手写的。
- **真跑了，不是"应该能通"**：在服务器上用同一个地址、同一把钥匙、同一个模型发了一句"只要回 PONG"，回来的正文就是 `PONG`，同时报出这次用了 272 个输入 token、16 个输出 token。
- **线上真实聊天也是这个地址**：每次平台付费的聊天都会在数据库里留一条用量记录，记录里带着所用钥匙的指纹（`0fbe54ac57206b1a`），和服务器上配置的那把钥匙指纹一模一样。也就是说，不是"某个测试脚本能通"，而是用户点开页面聊天，走的就是这个地址。

### 你本地（001 这台机器）

本机**不是**这个地址：本机环境里设了 `ANTHROPIC_BASE_URL=http://192.168.1.83:19080`，代码按优先级取到的是这个局域网网关；`config.yml` 里写的也是 `http://127.0.0.1:19080`。
所以在本机跑产品，连的是本地 19080 的网关；只有线上跑，才连 `https://claude-api.myaigchub.cn/v1`。
两边都能出结果——上一轮实测 `config.yml` 那条链路回 `PONG`、产品聊天 `[PASS] served=True errors=0`。

### 自己复核（不打印钥匙）

```bash
# 线上：用服务器自己的配置发一句，看回包
ssh landui-001 'cd /opt/typomaster && venv-prod/bin/python - <<"PY"
import os
for line in open("deploy/typomaster.env"):
    line=line.strip()
    if line and not line.startswith("#") and "=" in line:
        k,v=line.split("=",1); os.environ.setdefault(k,v.strip().strip("\""))
from src.agent_framework.llm_client import OpenAICompatibleResponsesClient
c = OpenAICompatibleResponsesClient.from_env()
print("地址:", c.config.base_url, "| 模型:", c.config.model, "| 可用:", c.is_enabled)
print(c.health_check())
PY'
```

> 下面这行"地址"会打出配置的 URL，但**不会**打出钥匙；钥匙只在请求头里用，脚本没打印。

### 这次顺手修好的两个坑

线上原先产品聊天是通的，但命令行/工具那一条路会报"LLM 没配置"——因为它只认 `OPENAI_*` 和 `config.yml`，不认服务器上真正配着的 `TYPOMASTER_PLATFORM_LLM_*`；而 `typomaster.env` 里还留着两行过期值（`OPENAI_API_KEY=` 空、`OPENAI_BASE_URL=http://127.0.0.1:19080` 但那个端口没有服务），旧代码把它们当作有效覆盖。

修完后线上实测（2026-12-29，部署完直接跑在服务器上）：

```
from_env base: https://claude-api.myaigchub.cn/v1 | model: deepseek-v4.1-flash | enabled: True
health: {'success': True, 'model': 'deepseek-v4.1-flash', 'base_url': 'https://claude-api.myaigchub.cn/v1', 'response_text': 'OK'}
LLM健康检查: {"success": true, ... "base_url": "https://claude-api.myaigchub.cn/v1", "response_text": "OK"}
DecisionAgent 样例决策: {..."decision_source": "llm", "model": "deepseek-v4.1-flash"}
```

即工具/CLI 侧也真正走上了 `https://claude-api.myaigchub.cn/v1`，不再是"假装配置好了"。改动是提交 `253641a`（回退平台网关）、`5956f46`（空值不算覆盖）、`10a8e52`（忽略失效的本地回环地址）。

## 二、免费额度——注册即送，每月 1000 万 token，按"当月已用"滚动

一句话版本：**每个用户每月自动获得 1000 万平台的 token 免费额度；用平台的钥匙聊天就从这个额度扣，用你自己贴的钥匙（BYOK）不扣；扣完了产品会明确告诉你"本月免费额度已用完，请换成你自己的 Key"，不会默默失败。**

### 怎么发：不用申请，第一次看用量就自动到账

- 用户第一次打开"用量"（页面初始化就会请求 `/api/v1/llm/usage`），后台发现这个月还没有这个人的账本就**当场建立一条**，发放 1000 万 token。之后再看不重复发。
- 代码位置：`app/backend/llm_quota.py:19`（默认 `10_000_000`，可用环境变量 `TYPOMASTER_FREE_MONTHLY_TOKENS` 改）；账本创建在 `app/backend/storage.py:313`，用的是"有就保留、没有就按额度插入"的写法，所以并发打开页面也只会发一次。已有的当月账本保留建账时的额度，新额度从下一个建账的月份起生效。

### 怎么滚动：按自然月

账本按 `YYYY-MM` 分区（`app/backend/llm_quota.py:33`）。到了新的一个月，就是一个新的分区，自动再来 1000 万；上个月用了多少不影响这个月的发放。

### 怎么扣：先扣 1 块做"闸门"，回复完成再补足真实用量

1. 请求开始前先试着扣 1 个 token（`reserve()`）。扣不动，说明额度已用完，直接拒绝，并给出中文提示（页面上是 `llm_quota` 错误，接口是 429）。
2. 模型回复结束后，拿到这次真实的 token 数，把剩下的补记上去（`settle(total)`）。所以账本最终数字 = 真实用量。
3. 只对**用平台钥匙**的请求扣；用户自己配的 Key（BYOK）记 `metered: False`，平台一分钱不出也不扣额度。

### 扣的是什么：输入 + 输出，**含缓存命中的部分**

"输入"包括新输入的 prompt 和命中缓存的 prompt——缓存只是便宜，不是免费，所以都计入额度。

### 实测数字

2026-12-29 用一台本地实例 + 真实 MySQL 用户（不是假数据，走的就是真实建用户流程）：

| 步骤 | 结果 |
| --- | --- |
| 新用户第一次看用量 | `granted=10000000, used=0, remaining=10000000` |
| 发一句"1+1 等于几" | 回复收到，报出 `input_tokens=4250, output_tokens=9`（其中缓存命中 4096） |
| 再看用量 | `used=4259, remaining=9995741` |
| 直接查数据库 | 账本 `used_tokens=4259`；用量表这一条 `total_tokens=4259`（input 4250 / output 9） |

两个数字完全对得上。**这里原本是错的**：修复前同一操作账本只记了 1 个 token，用量表记 0——因为网关有时把真实数字放在 `model_usage` 里、`usage` 字段全 0，旧代码在这种情况下直接"当这次免费"。这次已经修好（提交 `6210438`），并加了 5 条单测钉住这个行为。

### 1000 万 token 够干什么

一次真实聊天轮次的平台计量是 **约 4300 个 token**（输入 4250 + 输出 9，其中缓存命中 4096；输入里大部分是工具的说明与历史，缓存命中只让它变便宜、不改变计量）。据此：

- 1000 万 / 4300 ≈ **2300 轮对话**（缓存未命中的部分全算上也是这个量级）；
- 一个真实任务（扫描仓库 → 改拼写 → 开 PR）内部往往要多次调用模型，按每次任务 2~10 万 token 算，约 **100~500 个完整任务**；
- 换成钱：按这次实测的 `amount_usd≈0.003`/轮，1000 万 token 对应平台出资约 **7 美元**——是让用户"把产品用明白"的量，不是长期免费代理。

额度不够时的获取渠道见下一节。

### 用完会怎样

- 请求开始前就拒绝，不会"先扣一半再报错"；模型一次都没被调用（实测 `model_calls=0`）。
- 聊天框里直接弹出一条黄色提示，旁边就是按钮：**「去设置页填自己的 Key」**，点一下跳到设置页的"模型"标签、光标落在 Key 输入框。
- 拒绝的原文（界面里看到的就是这段）：

  > 本月的免费平台额度已用完（本月赠送 10,000,000 tokens，已用 10,000,000）。有两个办法继续用：
  > ① 现在就能用：打开「设置 → 模型」，把「API 地址」「模型名称」「API Key」换成你自己的 OpenAI 兼容服务（例如 https://api.openai.com/v1 + 你的 Key），保存后对话请求直连你的服务商，本平台不扣额度、不计费；
  > ② 等下个月 1 号：免费额度自动恢复，无需任何操作。

- 用量页面上能看到 `used / granted / remaining`、百分比，以及 `quota_state`（`available` 或 `exhausted`）和 `next_step`（去哪个页面、填哪三个字段）。

## 三、1000 万用完了，怎么继续用？（自己带 Key，三步）

平台额度只是"试用装"。用完之后**不用充值**——把模型换成你自己的，从此本平台不再计你的费。

### 第 1 步：准备三样东西

任何 **OpenAI 兼容**的服务都行（OpenAI 官方、DeepSeek、通义、硅基流动、自建网关……），你只需要手里有三样：

| 字段 | 长什么样 | 举例 |
|---|---|---|
| API 地址 | 以 `/v1` 结尾的地址 | `https://api.openai.com/v1`、`https://api.deepseek.com/v1` |
| 模型名称 | 服务商文档里的模型 id | `gpt-4o-mini`、`deepseek-chat` |
| API Key | 服务商给你的 `sk-...` | `sk-xxxx...`（只填进这个输入框，本平台不落库明文） |

### 第 2 步：填进去并保存

1. 登录后点右上角头像 → **「设置（含每月额度 / 自己的 API Key）」**（或直接打开 `/settings`）；
2. 停在"模型"标签页（页面顶部就是「平台额度用量（本月）」卡片）；
3. 把上面三样分别填进 **API 地址 / 模型名称 / API Key**，点 **「保存 LLM 配置」**；
4. 保存后浏览器本地会记住这份配置，**下一次发消息就生效**（不用重启、不用刷新登录）。

> 想换回平台额度：把 **API Key 清空、点保存**即可——留空就是"用平台"，此时才按本月额度计量。

### 第 3 步：怎么确认真的换成功了

发一句话，然后看两处：

- **设置页的「平台额度用量（本月）」**：`本月已用` 数字**不再增长**（自带 Key 的请求根本不进平台账本）；
- **聊天回复里**：正常拿到回答；如果因 Key/地址写错而失败，报错来自你自己的服务商（例如 401），而不是"本月免费额度已用完"。

命令行复核（不用登录网页，直接问接口，Key 只在服务端使用、不打印）：

```bash
# 换成你自己的 JWT 与三个字段；这里只看结果状态与账本数字
curl -s -H "Authorization: Bearer <你的登录 JWT>" \
     https://typomaster.myaigchub.cn/api/v1/llm/usage | head -c 400
# → "quota_state":"exhausted"（用完时）/ "available"；"next_step":{"path":"/settings",...}
```

### 三种来源对照

| 你的操作 | 谁出钱 | 扣不扣平台额度 | 月底恢复吗 |
|---|---|---|---|
| 什么都不填（平台钥匙在服务器上） | 平台 | **扣**（每月 1000 万，按自然月） | 每月 1 号自动恢复 |
| 填了自己的 API Key | **你自己**（付给你的服务商） | 不扣、不记账 | 与你无关 |
| 不登录、又没填 Key | —— | 直接拒绝（要先登录才能领额度） | —— |

## 遗留风险（说清楚，不藏着）

1. **价格表没配时金额是按 SDK 自报的成本记的**（`TYPOMASTER_PLATFORM_LLM_PRICING` 未设）。额度（token 数）是准的，`amount_usd` 只是参考。
2. **工具侧计量在拿不到真实用量时是估算**：技能/工具调用没有流式 usage 事件，拿不到真实数字时按 prompt 长度估算，属于保底不失真过多，但不是精确值。
3. **线上工具侧客户端以前读不到平台凭据**，本次已修并已部署、已实测（见第一节末）。`typomaster.env` 里那三行过期值这次是用代码兼容掉的，没有去改服务器配置——留着不影响行为，但以后清理可以顺手删掉。
4. **额度闸门是"先扣 1、事后补足"**：若一次请求在中途崩掉、没有走到结算，账本只会留下那 1 个 token（偏少，不会多扣）。

## 复现索引

- 地址与连通：本文第一节的两条命令；历史详尽版见 `docs/LLM_API_AVAILABILITY_2026-12-29.md`。
- 额度与计量代码：`app/backend/llm_quota.py`、`app/backend/storage.py`（`get_llm_quota` / `add_llm_quota_usage`）、`app/agent/runtime.py`（`_meter_usage` / `_settle_quota`）。
- 账号计量解析：`src/agent_framework/claude_sdk_runtime.py` 的 `_usage_event` 与 `_usage_from_model_usage`，单测 `tests/unit/test_usage_event_billing.py`。
- 额度单测：`tests/unit/test_llm_quota.py`、`tests/unit/test_tool_llm_allowance.py`。
- "用完怎么办"的接口字段：`GET /api/v1/llm/usage` 返回 `quota_state` 与 `next_step`；SSE 拒绝事件带 `code=llm_quota`、`quota`、`next_step`（`app/agent/runtime.py` 的 `chat_stream` 拒绝块）；页面入口在 `app/frontend/src/components/AIChat/index.tsx`（黄色提示 + 按钮）与 `app/frontend/src/pages/Settings.tsx`（额度卡片 + 「填入自己的 API Key」按钮）。
- 全链路实测脚本：`scripts/llm_allowance_e2e.py`（8 步，含 BYOK 零记账），单测 `tests/unit/test_llm_quota_gate.py`（BYOK 不碰账本）、`tests/unit/test_main_api.py::TestLlmQuotaEndpoint`。
