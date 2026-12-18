# 沙箱工作区（产品）· 2026-12-19

把「沙箱」从运维 API 变成一件用户会用的产品功能：**上传一个项目，在远端隔离
worker 上跑命令，页面上直接看输出和产物。** 本篇记录交付了什么、安全边界在哪、
以及生产环境怎么验证的。

## 用户看到什么

侧边栏新增 **沙箱**（`/sandbox`）：

1. 拖入 `.zip / .tar / .tar.gz / .tgz`（≤ 8 MB，≤ 2000 个文件）；
2. 选或输入命令（`python3 main.py`、`python3 -m pytest -q`、`npm test`…）；
3. 看状态（排队 / 运行中 / 完成 / 失败 / 已取消）、`stdout` / `stderr`、
   逐文件产物、回执是否验证、以及当前在线 worker 数；
4. 可取消、可删除、可对同一工作区反复重跑（每次从干净目录开始）。

## 数据流

```
浏览器 ── multipart ──▶ POST /api/v1/workspaces        （FastAPI，登录用户）
                        解压 + 逐成员校验 → 主机侧 staging
       ── POST /workspaces/{id}/run ──▶ 队列化一个签名任务（files 进任务体）
                                              │
       洛杉矶 worker（只出站） ◀── /jobs/claim ─┘
         物化文件 → bwrap 内执行（nobody / 无网络 / 只写自己目录）
       ── /jobs/{id}/result（带 HMAC 回执）──▶ 控制面
       控制面 sync ──▶ sandbox_workspaces 行 ──▶ GET /workspaces/{id} 页面轮询
```

没有共享文件系统：控制面把工作区文件 base64 放进**被签名的任务体**，worker 在
自己的 work dir 里落盘。所以 worker 可以在任何地方（NAT 后、境外 VPS）。

## 关键实现

| 位置 | 作用 |
|---|---|
| `app/backend/workspaces.py` | 解压校验、命令策略、工作区存储、队列→行镜像 |
| `app/backend/workspace_routes.py` | 面向用户的 HTTP（全部 `require_login`，按 `user_id` 过滤） |
| `app/backend/storage.py` | `sandbox_workspaces` 表与 CRUD |
| `agent-sandbox/agent_sandbox/runner.py` | `files` 物化、`reset_work_dir`、产物收集跳过 VCS/缓存目录 |
| `agent-sandbox/agent_sandbox/channel.py` | `files` 进入签名信封（发布方不能改文件而验签通过） |
| `app/frontend/src/pages/Sandbox.tsx` | 页面（拖拽上传、轮询、产物展开、worker 在线数） |

## 安全决策（每条都实测过）

**压缩包**：逐成员校验——拒绝绝对路径、`..`、符号链接/硬链接/设备节点；成员数和
解压总量有上限；一次穿越就拒绝整包（不是静默跳过）。目录只有元数据时也拒绝。

**命令**：argv 白名单（python/pytest/node/npm/go/cargo/make/…）。另外拒绝：
- 路径型 argv[0]（`./x.sh`、`/bin/sh`）；
- shell 元字符（`&& ; | $(` 等）——本来也不执行字符串，直接告诉用户不支持；
- 内联代码开关 `-c / -e / --eval`——否则 `python -c` 能把任意二进制塞进白名单；
- 非测试模块的 `python -m`（`http.server` 会开监听、`pip` 会改环境，只放
  `pytest / unittest / pipenv`）。

**归属**：匿名 401；别人的工作区读 404、跑 400；任务 `tenant_id` 是用户 id；
`secret_env` 恒空——用户的 GitHub/LLM 凭据**从不进入任务**。

**回执**：worker 用每 worker 派生的密钥对结果签名，控制面验签并把结论存进结果行，
页面显示「回执已验证」或「未通过」。

**重跑隔离**：`reset_work_dir=true`，每次任务先清空自己的 work dir，再写本次文件。
否则第二次跑会看到上一次留下的产物（实测确认三次重跑都只有 `probe.py`）。

## 生产验证（2026-12-19，landui-001 → vps-lax）

- 控制面 `agent-sandbox 0.7.0`，worker 同步升级并重启；`/sandbox/health` 正常，
  worker `lax` 在线。
- 真实闭环：`create → run → done`，**2 秒**完成；`receipt_verified: True`；
  `uid: 65534`；`out.txt=PONG-PROD`；产物 `main.py / out.txt / readme.md`。
- 攻击面（全部 PASS）：zip 穿越、`rm -rf /`、`/bin/sh -c`、`python3 -c`、
  `python3 -m http.server`、产物绝对路径、匿名读写、跨用户读/跑、匿名 worker 端点、
  超大上传、未知 id。
- 敌意工作负载（作为普通用户上传，生产上真跑）：
  `/etc/shadow` 拒绝、`/root`/`/home` 不存在、`/etc` `/usr` 只读、
  `CapEff=0`、`Seccomp: 2`、`unshare -Ur` 返回 1、`127.0.0.1:50120/3306` 拒绝连接、
  DNS 失败、`/dev/shm` 私有。
- 跨租户：攻击者工作区里 `/srv/agent-sandbox/work` 下**看不到**其他工作区目录
  （受害者先写 `secret.txt`，攻击者 `os.listdir` 为空、LEAKS=[]）。

## 已知边界

- `network=False` 是本功能的固定策略；需要联网的构建（`npm install` 等）目前
  要在网络开着的 worker 上另行提交。若放开，必须把 worker 放在没有同机敏感服务
  的机器上（`network=True` 会共享宿主网络命名空间）。
- 任务体带文件，因此上限是 8 MB / 2000 文件；更大的仓库应走 worker 侧 clone。
- 工作区行按 `updated_at` 保留，未做自动清理；删除工作区会连带删除 staging 与任务。
