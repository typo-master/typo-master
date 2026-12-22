# Agent 沙箱运行时设计总览（2026-12-23）

回答两个问题：**现在基于哪个开源项目做的**，以及**能不能满足需求**。

## 一、底座：bubblewrap（bwrap）

不是"沙箱即服务"，也不是 microVM，而是 Linux 自带的**命名空间 + 能力 + seccomp** 三件套的执行器，由 bubblewrap 组装。

| 候选 | 为什么不选 |
|---|---|
| Firecracker / Cloud Hypervisor（microVM） | 开发机与 landui 控制面**都没有 `/dev/kvm`**，实测不可用 |
| gVisor（runsc） | 同上，且 runsc 依赖的内核接口在容器内不可用 |
| E2B / Daytona / OpenSandbox | 自带控制面与镜像体系，对"单机 + 远程 worker"的规模过重；且它们本身也是 bwrap/gVisor 之类的封装 |
| nsjail | 与 bwrap 能力重叠，bwrap 更小、发行版直接装、AppArmor profile 有官方模板 |

bwrap 提供的正是我们需要的原语：user/pid/mount/net/ipc/uts/cgroup 命名空间、`--cap-drop all`、`--seccomp`、`--uid/--gid` 映射、`--die-with-parent`、`--disable-userns`（≥0.7）。

## 二、两个部署形态

```
浏览器 ──▶ 控制面（FastAPI + MySQL）          ← 只入队/签发 token/验回执，从不执行
                ▲
                │ HTTPS  /jobs/claim · /heartbeat · /jobs/{id}/result（只出站）
                │
         worker（宿主 systemd 或容器）        ← 唯一跑不可信代码的地方
           └─ bwrap：nobody / 空能力 / 私有命名空间 / seccomp / 资源上限
```

- **库**（`agent_sandbox.sandbox`）：`SandboxPolicy` + `run()`，进程内嵌入即可用。
- **worker**（`agent_sandbox.runner`）：拉模式执行器，可放 NAT 后 / 境外 VPS / 容器。
- **控制面**（`app/backend/sandbox_control.py`）：队列、租约、HMAC 签名、能力路由。

## 三、需求符合度矩阵（逐项，均为实测）

| 需求 | 实现 | 实测结论 |
|---|---|---|
| 不跑在服务身份下 | bwrap `--uid/--gid 65534` | 沙箱内 `uid 65534`、`CapEff=0` |
| 文件系统最小可见 | 只绑 `/usr /lib /bin /etc` + 显式 read_roots；仅一个可写目录 | `/etc/shadow`、`/root`、`/home` 不可读 |
| 进程隔离 | 新 PID 命名空间 + `--die-with-parent` | 看不到宿主 PID；超时杀整棵树 |
| 禁嵌套命名空间 | `--disable-userns`（≥0.7）；0.6.1 用 seccomp 拦 clone 命名空间位 | `clone NEWPID/NEWUSER/…` 全 EPERM，线程/多进程仍正常 |
| 危险 syscall | seccomp 黑名单（ptrace/bpf/io_uring/keyctl/perf/userfaultfd/模块/挂载族/setns/unshare…） | 全 EPERM |
| 资源上限 | rlimit 在沙箱**内部**生效 + wall-clock 超时 + 输出截断 | fork 上限、CPU 上限实测生效 |
| 网络默认关 | `--unshare-all` 不带 `--share-net` | 无出网 |
| **网络开但不碰宿主** | **userns + netns + slirp4netns（0.9.0）** | `127.0.0.1` 与 `10.0.2.2` 不可达；`1.1.1.1:80` 可达；DNS 可用；同机 Redis/MySQL **不可达** |
| 失败语义 | 进不去命名空间就拒绝（`SandboxUnavailable`） | 无 bwrap/缺 slirp/缺 tun 均 fail-closed |
| 跨机器 | worker 只出站，控制面不开端口 | LA ↔ 中国控制面链路实测完成 |
| 任务完整性 | HMAC 覆盖 argv/policy/env/files/nonce；回执同样签名 | 伪造/重放/他人任务全部被拒 |
| 能力路由 | 闭集 `sandbox/files/artifacts/reset/network/net-isolated`，两侧各持一份 | 不覆盖要求的 worker 会跳过该任务 |
| 仓库代码不触发执行的工具 | git `-c` 钉死 hooks/fsmonitor/sshCommand/askPass/credential helper | `.git/config` 设 `core.fsmonitor="touch X"` 不再被执行 |
| 用户凭据不落任务 | `secret_env` 恒空；输出脱敏 | 用户 token/LLM key 从不进入 job |

**结论：满足。** 除控制面克隆（见下）外，所有维度都已落地并被真实执行验证。

## 四、已知边界（诚实记录）

1. **控制面克隆走宿主网络**：Ubuntu 24.04 的 `apparmor_restrict_unprivileged_usernames=1`
   让 slirp4netns 的 `unshare` 失败（bwrap 有 profile 才能用）。控制面因此
   "能隔离就隔离，否则一次告警后走宿主网络"——那里只跑 `git`（hooks/fsmonitor/
   credential helper 已禁用），任意项目代码在 worker 上跑（fail-closed）。
   彻底消除需要：给 slirp4netns 配 AppArmor profile，或把克隆整体挪到 worker。
2. **内核漏洞本身**：bwrap 只收窄可达面，宿主内核仍需打补丁。优先"宿主直跑 +
   systemd 丢能力"而非 `--privileged` 容器（后者逃逸≈全能力）。
3. **`network=True` 的数据外传**：作业能读到的内容可以发出去，`secret_env` 脱敏
   是唯一防线。
4. **工作区上传上限**：8 MB / 2000 文件（文件随任务体传输，无共享文件系统）；
   更大的仓库应走 worker 侧 clone。

## 五、本轮（2026-12-22）做了什么

把第 1 类之外的最后一项暴露——网络——从"共享 worker 网络命名空间"改成独立
netns。细节与三个生产真 bug见 `docs/SANDBOX_NETWORK_ISOLATION_2026-12.md`。
