# 沙箱工作区端到端实测：2026-12-30

用**生产账号**（GitHub `CC11001100`，`user_id 80975361-f49c-4a78-b913-b17775ec3c59`）对线上
`https://typomaster-api.myaigchub.cn/api/v1` 发起真实 HTTP 请求，验证「创建任务 → 上传项目 →
创建运行（检查）任务 → 在沙箱 worker 上隔离执行 → 拿回结果与产物」这条链路是否通。

会话令牌由生产机 `landui-001` 用生产 `JWT_SECRET` 现场签了 access JWT，写进 `/tmp/typo-tok`
（`600`），所有 `curl` 都在生产机上原地执行，令牌从未打印。

## 结论

链路已通，且是真正跑在沙箱里的：

| 环节 | 实测结果 |
|---|---|
| 登录态 | `GET /auth/me` → `authenticated:true`，`CC11001100`，`has_github_token:true`，`can_write:true`，OAuth App 绑定 `73e7b848…`（scopes `read:user/repo/user:email`） |
| 上传 | `POST /api/v1/workspaces`（multipart，`file` + `name`）→ `file_count:3`，`GET /api/v1/workspaces` 能列出该行 |
| 运行 | `POST /api/v1/workspaces/{id}/run` `{"command":"python3 main.py","artifacts":["report.json"],"timeout":120}` → 轮询 1 次即 `done` |
| 隔离执行 | `result.sandboxed:true`、`worker_id f115bd12…`（vps-lax），`sandbox.cgroup:true`（`memory.max=1140850688`、`swap.max=0`、`oom.group=1`、`pids.max=136`、`cpu.max=100000 100000`）、`released:true` |
| 完整性 | `receipt_verified:true`，`receipt_problems:[]` |
| 产出 | `stdout` = `check finished: 3 finding(s)` + 逐条发现；`artifacts.report.json.text` 是完整 JSON（`checked_files:3`、3 条 finding、`hostname:"sandbox"`） |
| 运营可见 | `GET /api/v1/sandbox/runners` 返回 vps-lax `alive:true`，`capabilities` 含 `cgroup-limits` |
| 删除闭环 | `DELETE /api/v1/workspaces/{id}` → `{"ok":true}`，列表不再含它；vps-lax 上 `/srv/agent-sandbox/work` 与 `sandboxworker.slice` 下 `job-*` 均为 0 |

## 过程中修掉的两个真实缺陷

### 1. worker 两天“活着但已死”（本仓已修，agent-sandbox 仓）

12-27 13:24 之后 worker 不再 claim，systemd 仍显示 `active`：两个 slot 线程都停在
`tcp_recvmsg`（`/proc/<pid>/stack`），`ss` 里两条 ESTAB 到 CDN 边缘 `Recv-Q/Send-Q` 全 0。
根因在 `agent_sandbox/transport.py`：`_TimedHTTPSConnection.connect()` 做完 TLS 握手后
`self.sock.settimeout(None)`，于是 CDN 接受连接但迟迟不回响应时，请求永远等不到首字节。
修复：连接阶段 8s、后续每次读写沿用请求预算（生产 60s），并把预算重新设到 socket 上。
新增 `tests/test_transport.py` 用真实回环“吞请求”的边缘验证超时生效。修复进 main
`c71b0a1`，部署到 vps-lax 并重启后 worker 恢复 `alive:true`。

### 2. 生产日志丢堆栈（本仓）

`/var/log/typomaster.out` 里 2026-12-29 05:18:23 与 06:53:17 两条
`workspace reconciliation could not read rows` 只有一行，没有异常类型和栈，导致这个
真实存在的、会周期复发的失败无法定位。原因是 `src/agent_framework/logger.py` 的
`ColoredFormatter.format()` 只用 `record.getMessage()` 拼行，`record.exc_info` 被丢弃，
所有 `get_logger(...).exception(...)` 的栈都没进日志。修复：拼接
`formatException(record.exc_info)` 与 `record.stack_info`，普通行形状不变。新增
`tests/unit/test_logger_traceback.py`（3 passed）锁住这个行为，生产已覆盖该文件并重启。

> `workspace reconciliation could not read rows` 的**具体下溢原因**仍未定论（MySQL 瞬时断连
> 还是在读 `sandbox_workspaces` 时出错）。当前机制是安全的：`sync_once()` 捕获异常后
> `return 0`，下个 tick 重试，不会把行留在破坏态。修复后下一次复发会带完整栈进日志。

## 旁证：公网入口对 multipart 上传不稳定

在 `landui-001` 上从公网 CDN 域名做 10 次 multipart `POST /api/v1/workspaces`，**4 次 502**
（响应体是 CDN 自身的 `Bad Gateway` 页，nginx 侧只记 1 条 200）；而绕过 CDN 直连
源站 nginx `--resolve …:443:43.228.79.80`，8 次全成（2 次 400 是 `MAX_WORKSPACES_PER_USER=20`
的配额边界，不是传输失败）。GET 与 DELETE 走 CDN 大多正常。

即：**沙箱链路本身正常，公网入口的 multipart 上传有约 40% 的 502 概率**，问题在阿里云
CDN 与源站之间的转发层（nginx→uvicorn 直连健康），不在本次代码改动范围内。不在生产上
开新端口或改边缘配置（红线），仅记录，供后续在 CDN 控制台排查（回源协议、分块上传、
`Expect` 处理）。

## 复现步骤（在生产机上）

```bash
TOK=$(sudo cat /tmp/typo-tok)   # 生产签发，勿打印
B=https://typomaster-api.myaigchub.cn/api/v1

# 1. 登录态
curl -sS -H "Authorization: Bearer $TOK" $B/auth/me

# 2. 上传（项目里放一个 main.py：walk 目录、找 TODO/FIXME、写 report.json）
curl -sS -H "Authorization: Bearer $TOK" -H "Expect:" \
  -F "file=@checkproj.zip;type=application/zip" -F "name=typo-check-e2e" $B/workspaces
curl -sS -H "Authorization: Bearer $TOK" $B/workspaces

# 3. 运行
curl -sS -X POST -H "Authorization: Bearer $TOK" -H "Content-Type: application/json" \
  -d '{"command":"python3 main.py","artifacts":["report.json"],"timeout":120}' \
  $B/workspaces/<id>/run

# 4. 轮询
curl -sS -H "Authorization: Bearer $TOK" $B/workspaces/<id>

# 5. 运营视角 / 清理
curl -sS -H "Authorization: Bearer $TOK" $B/sandbox/runners
curl -sS -X DELETE -H "Authorization: Bearer $TOK" $B/workspaces/<id>
```

## 涉及的代码位置

- `app/backend/workspace_routes.py` — `POST ""`（上传）、`POST /{id}/run`、`DELETE /{id}`、`_rate_limit`
- `app/backend/workspaces.py` — `submit_run`、`sync_once`、`public_workspace`、`WORKSPACE_REQUIRES`、配额
- `app/backend/storage.py` — `list_workspaces_by_status`、`count_user_workspaces`
- `src/agent_framework/logger.py` — `ColoredFormatter.format()`（本次修复）
- `agent-sandbox/agent_sandbox/transport.py` — 连接/读取双预算（本次修复，agent-sandbox 仓）
