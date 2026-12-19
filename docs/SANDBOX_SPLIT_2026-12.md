# 沙箱拆分与容器化（2026-12-19）

把「执行」从后端进程里彻底拿出去，做成**只出站申请任务、与后端容器隔离的独
立 worker 容器**；同时把 worker 内核按职责拆成模块。

## 形态

```
浏览器 ──▶ 后端容器（FastAPI + MySQL）                  ← 控制面，不下发执行
                 ▲
                 │ HTTPS  /jobs/claim · /heartbeat · /jobs/{id}/result
                 │        （worker 只出站；后端不为它开任何端口）
                 │
         worker 容器（bubblewrap + nobody）              ← 唯一跑不可信代码的地方
```

后端进程不再执行任何用户命令；它只入队、签名、验回执、把状态镜像给页面。
worker 可以在另一台机器、另一个 docker 网络、境外 VPS，只要有到 API 的出站。

## worker 内核拆分（agent-sandbox 0.8.0）

| 模块 | 职责 |
|---|---|
| `agent_sandbox/job.py` | 线上模型：Job / JobResult / RunnerConfig / 稳定身份 |
| `agent_sandbox/transport.py` | 出站 HTTP，连接阶段有硬上限（SYN 黑洞不会卡死） |
| `agent_sandbox/protocol.py` | enrol / hello / claim / heartbeat / report，验签与防重放 |
| `agent_sandbox/execution.py` | 钳制策略、落输入文件、bwrap 执行、产物收集、脱敏 |
| `agent_sandbox/capabilities.py` | 闭集能力与协商 |
| `agent_sandbox/runner.py` | 循环、退避、重试、CLI（re-export 全部旧符号） |

旧的单文件 `runner.py` 的每个导入路径都仍然可用（re-export），控制面代码不改。

## 能力协商

worker 在 hello 和每次 claim 上报能力（`sandbox/files/artifacts/reset/network`，
闭集）；job 声明 `requires`；控制面只在能力覆盖时派发，worker 再校验一次。
未定义的能力**既不能请求也能不冒充**：能力集在 worker 与控制面各有一份数据副本
（测试断言两者相同）。

## 容器（`deploy/docker/`）

- 镜像：`python:3.12-slim` + Debian `bubblewrap`，uid 1000 非 root，`runner doctor`
  可在构建期体检。
- 运行：`--privileged --read-only --tmpfs /tmp --user 1000:1000 -v <work>:/srv/agent-sandbox/work`
  - **必须 `--privileged`**：实测 cgroup v2 下 `seccomp/apparmor=unconfined` 和
    `--cap-add SYS_ADMIN` 都不够，bwrap 报 `Can't mount proc … Operation not permitted`；
    privileged 才能建 user+mount 命名空间。
  - privileged 只是**容器外**；容器**内**的作业仍被 bwrap 锁住（实测 uid 65534、
    `CapEff=0`、`Seccomp:2`、`/etc/shadow` 拒绝、`/dev/shm` 私有、无网络）。
- 工作卷必须归 uid 1000；新建命名卷是 root 属主，否则任务报
  `Permission denied: '/work/<job-id>'`（实测踩过，已写进 docs/DOCKER.md）。

## 两条生产真 bug（拆分/联调中发现并修复）

1. **派发签名漏字段**：控制面构造的签名信封没带 `requires`，而 worker 对**整个**
   线上体验签 → 带能力要求的任务全部"claimed, refused, silently dropped"。已让
   信封与 `to_worker()` 完全一致，并加回归测试（按控制面派发方式签、按 worker
   方式验）。
2. **int/float 签名不稳定**：JSON 把 `lease_seconds: 60` 写成 `"60"`、`60.0`
   写成 `"60.0"`，生产方发 int、消费方解析成 float → 合法签名被拒。已在签名前
   规范化数值字段并加测试。

## 生产实测

- 本机（上海开发机）起一个 worker **容器**，经公网 HTTPS 对接 landui-001 控制面：
  一次性 bootstrap 码在容器内换 token → 容器 worker 注册并显示能力
  `['artifacts','files','network','reset','sandbox']` v0.8.0。
- 从生产 API 提交批量工作区任务：洛杉矶 worker 与本机容器 worker 都领到并执行，
  `uid 65534`、产物正确、回执验签通过。
- 跨容器控制面/worker 联调拿到 `out.txt = FROM-WORKER-CONTAINER`、`uid 65534`。

## 边界

- 当前 worker 镜像依赖 `--privileged`；更细的替代是宿主/VM 直跑（systemd unit，
  非 root + ProtectSystem），本仓库两者都支持。
- 控制面在内存里维护队列与 hello（重启后 worker 2 分钟内重新上报）；跨重启的
  队列已落盘到 `$TYPOMASTER_DATA_DIR/sandbox/queue.json`。
- 还没有镜像发布流水线：`deploy/docker/Dockerfile` 与 compose 可用，GHCR 推送
  需在 CI/运维侧执行。
