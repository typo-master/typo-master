# LLM API 可用性实测（2026-12-29）

结论先行：**两条链路都可用**——`config.yml` 指向的本机网关可用，平台网关（prod 与本地注入的 `TYPOMASTER_PLATFORM_LLM_*`）可用，产品聊天能收到真实模型回包，用量事件与免费额度账本完全对得上。实测中发现并修复了两处"会让已配置的 API 看起来不可用"的缺陷（见末节）。

## 结论表

| 链路 | 端点 / 模型 | 判定 | 关键证据 |
| --- | --- | --- | --- |
| `config.yml` 的 `llm` 段直连 | `http://127.0.0.1:19080` + `deepseek-v4.1-flash` | **可用** | HTTP 200，`content='PONG'`，`usage.total_tokens=50`（prompt 36 / completion 14 / reasoning 11），5.50s |
| 项目自带客户端 | 同上，`OpenAICompatibleResponsesClient` | **可用** | `generate_text()` `success=True text='PONG'`；`health_check()` `success=True response_text='OK'` |
| 本地产品链路 | 127.0.0.1:50123，平台凭据注入本机网关 | **可用** | e2e `[PASS] 2 served=True errors=0`、`[PASS] 3 used=0->4331 total_usage=4331` |
| prod 产品链路 | landui-001 `127.0.0.1:50120`，`TYPOMASTER_PLATFORM_LLM_*` | **可用** | e2e `[PASS] 2 served=True errors=0`、`[PASS] 3 used=6042->8855 total_usage=8855`；`llm_usage` 最新行 `model=deepseek-v4.1-flash input_tokens=2761 output_tokens=52` |
| CLI `llm-check` | `DecisionAgent` 的 `recommend_action` | **可用** | `decision_source=llm`、`model=deepseek-v4.1-flash`，非 rule-based 降级 |

## 复现命令

### 1. 直连 config.yml 的网关（不经过产品）

```bash
cd /home/cc11001100/github/typo-master/typo-master
venv311/bin/python -c "
import yaml; from src.agent_framework.llm_client import OpenAICompatibleResponsesClient
c = OpenAICompatibleResponsesClient.from_config(yaml.safe_load(open('config.yml')))
print(c.health_check())"
```

期望：`{'success': True, 'model': 'deepseek-v4.1-flash', 'base_url': 'http://127.0.0.1:19080', 'response_text': 'OK'}`。

### 2. CLI 健康检查（走 `from_env`）

```bash
venv311/bin/python -m src.scripts.web3_typo_hunter_cli llm-check
```

期望两行：`LLM健康检查: {"success": true, ... "response_text": "OK"}` 与 `样例决策: {..."decision_source": "llm"...}`。

### 3. 产品链路（聊天 → 计量 → 账本）

先起一个只绑回环的本地实例，把平台凭据指向同一网关（**不要**把密钥写进命令行历史/日志，示例用环境变量注入）：

```bash
TYPOMASTER_PLATFORM_LLM_BASE_URL=http://127.0.0.1:19080 \
TYPOMASTER_PLATFORM_LLM_API_KEY=<从 config.yml 或密钥管理读取> \
TYPOMASTER_PLATFORM_LLM_MODEL=deepseek-v4.1-flash \
  venv311/bin/python -m uvicorn app.backend.main:app --host 127.0.0.1 --port 50123
```

生成短期 JWT（脚本只打印长度），然后跑 e2e：

```bash
venv311/bin/python scripts/llm_allowance_e2e.py --base-url http://127.0.0.1:50123
# 需要 TYPOMASTER_E2E_JWT 环境变量；只打印 "JWT length: N"，不打印令牌本身
```

期望：`[PASS] 1 / 0 / 2 / 3`，其中第 3 步形如 `used=0->4331 total_usage=4331`（数字随模型输出浮动，但两个数必须相等）。live 模式下 4–8 步无控制面时是 **SKIP**（不是 PASS）。

prod 复验（在 landui-001 本机执行，JWT 落在 `/tmp` 且用完即删）：

```bash
cd /opt/typomaster && TYPOMASTER_E2E_JWT=$(cat /tmp/e2e-prod-jwt) \
  venv-prod/bin/python scripts/llm_allowance_e2e.py --base-url http://127.0.0.1:50120
```

## 当次真实输出摘要

本地实例：

```
[PASS] 1. 额度已发放 — status=200 granted=1000000 used=0
[PASS] 0. 创建会话 — status=200
[PASS] 2. 流式平台聊天被服务 — status=200 served=True errors=0
[PASS] 3. llm_usage 随真实调用增长且账本一致 — used=0->4331 total_usage=4331
4/9 steps passed
```

prod 实例：

```
[PASS] 1. 额度已发放 — status=200 granted=1000000 used=6042
[PASS] 0. 创建会话 — status=200
[PASS] 2. 流式平台聊天被服务 — status=200 served=True errors=0
[PASS] 3. llm_usage 随真实调用增长且账本一致 — used=6042->8855 total_usage=8855
4/9 steps passed
```

SQL 复核（本地库 + prod 库同一查询）：

```sql
SELECT period, granted_tokens, used_tokens FROM llm_quota_ledger WHERE user_id = '<测试用户>';
SELECT source, SUM(total_tokens), COUNT(*) FROM llm_usage WHERE user_id = '<测试用户>' GROUP BY source;
```

结果：本地 `used_tokens=4331` / `llm_usage SUM=4331`（1 行 platform）；prod `used_tokens=8855` / `llm_usage SUM=8855`（3 行 platform）——两个视图是同一笔钱。

## 失败时的可读报错

预算真被烧完时，客户端不再只回一句 "No text output found in response"，而是指出原因：

```
No text output found in response; the model hit the token budget before producing
text (max_tokens=10) — raise max_output_tokens
```

这是 2026-12-29 实测复现的原始报错场景：`deepseek-v4.1-flash` 是推理模型，先写 `reasoning_content` 再写 `content`，旧的 `health_check` 只给 10 个输出 token，`finish_reason=length` 时 `content` 仍为空，健康端点被判成不可用。

## 本轮修掉的两个缺陷

1. **`health_check` 预算过小**（`src/agent_framework/llm_client.py`）：`max_output_tokens` 10 → 128；空文本且 `finish_reason=length` 时给出"提高 max_output_tokens"的可读错误。回归：`tests/unit/test_llm_client_transport.py`（7 条）。
2. **`from_env()` 忽略 `config.yml`**（同文件）：CLI 侧 agent 用 `from_env()` 构造客户端，旧实现传空 dict，导致 `llm-check` 在已配置的机器上报 "LLM is not configured"。新增 `_project_llm_config()`（先 `cwd/config.yml`，再仓库根；环境变量仍优先）。回归：同上文件 3 条。

附带：`scripts/redeploy-landui-001.sh` 的 `--delete` 会删/覆盖服务器自己的 `.vibe-anchor/goal`，已加入 EXCLUDES（dry-run 现为"无删除项"）。

全量单测：`venv311/bin/python -m pytest tests/unit -q` → `545 passed`。

## 已知限制与遗留风险

- 平台网关默认端点是 `https://claude-api.myaigchub.cn/v1`（`PlatformLLMConfig.DEFAULT_BASE_URL`），本次 prod 实测用的是部署环境注入的 `TYPOMASTER_PLATFORM_LLM_*`（长度 34 的 base 与 `deepseek-v4.1-flash`）。换网关/换模型后应重跑第 3 节脚本两态。
- live 模式 4–8 步（额度耗尽拒绝、BYOK 零记账、恢复额度）需要控制面（直改账本或专用实例），无控制面时恒为 SKIP；它们的完整验证在进程内模式（`venv311/bin/python scripts/llm_allowance_e2e.py`，9 步全 PASS）。
- 本机 `ANTHROPIC_*` 环境变量指向 `http://192.168.1.83:19080`（局域网地址）且模型为 `deepseek-v4.1-flash-eco`，与 `config.yml` 的 `127.0.0.1` / `deepseek-v4.1-flash` 不同——`OPENAI_*` 优先于 `config.yml`，`ANTHROPIC_*` 只影响 SDK 子进程；排查"到底走了哪个端点"时以日志里的 `base_url` 与 `model` 为准。
- 网关计费明细在回包的 `usage.opencode`（`billing_source=go`、`list_cost`、`allowance`）；本仓库的 `llm_usage.amount_usd` 由本地价格表计算，两者不必相等。
