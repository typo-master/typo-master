# 协议安全审查：worker ↔ 控制面（2026-12-20）

前提：worker 里跑的是**不可信代码**，所以"一个 worker 被攻破"是现实假设，而
不是极端情况。审查的问题是：拿到**一个合法 worker token** 的进程，能用协议做
什么？以及如果沙箱本身被逃逸，逃逸落到什么权限？

每条结论都对应一个可复现的攻击或实测，而不是读代码的推断。

## 一、协议层：三个真实缺陷（均已修复，线上验证）

### 1. 任何 token 都能上报别人的任务结果（完整性，最严重）

修复前，只要持有一个合法 worker token，就能 `POST /jobs/{any-id}/result`：
- 控制面把任务标记 `done`，把**攻击者选择的 stdout** 存进用户页面；
- 真实 worker 随后上报会被 `404`，**真实结果永久丢失**；
- 页面只显示"回执未验证"，用户仍会看到伪造输出。

实测（修复前）：
```
attacker B submits result for victim's leased job -> 200, state=done, stdout=FORGED
```

修复：结果必须来自**持有该租约的那个 token**，且签名必须通过。
- 别的 token → `403`
- 签名不过 → `400`（不是存下来标记未验证）
- 任务已完成 → `409`

### 2. 心跳接受请求体自报的 worker_id（可用性）

`POST /jobs/{id}/heartbeat` 曾以请求体里的 `worker_id` 作授权，攻击者可用自己
的 token 冒充别人的 id 延长/取消别人的租约。修复：只认 token 身份。

### 3. claim 把自报的 worker_id 当租约所有者（身份冒充）

队列里记录的是请求体里的 `worker_id`，攻击者可在队列和运维视图里冒充其他机器。
修复：租约绑定 token 身份；自报 id 降级为**展示字段** `worker_runtime_id`，
不参与任何授权。

### 线上验证（部署修复后，真实生产 API）

```
issue A: 200 / issue B: 200
A claim: 200 | got victim job: True
B result for A's job:       403 job is not leased to this worker
B heartbeat as A:           404
A result WITHOUT valid signature: 400 result receipt did not verify: …
```

回归测试：`tests/unit/test_sandbox_protocol_security.py`（5 个攻击，全部被拒），
并加了队列状态自动重置，避免测试间污染掩盖问题。

### 协议其余面（审查结论：可接受）

| 面 | 结论 |
|---|---|
| 任务体完整性 | HMAC-SHA256 覆盖 argv/policy/env/files/requires/nonce/issued_at；worker 验签、拒绝过期（>5min）与重放（nonce 只认一次）。 |
| 结果完整性 | 回执覆盖 stdout/stderr/artifacts 的 SHA-256；控制面验签。 |
| 令牌存储 | 只存 SHA-256 指纹，不存原值；撤销按 worker 粒度。 |
| 泄漏 | `secret_env` 点名的值在 stdout/stderr/产物里替换；产物路径在边界内解析，符号链接逃逸拒绝。 |
| 未授权入口 | claim/heartbeat/result 需 worker token；submit/enrol/bootstrap/revoke 需 admin。enrol 的一次性码 15 分钟、单次。 |
| 体积 | 结果 >4MB 在存储前 413；worker 侧产物 1MB/任务、200KB/文件。 |

**已知但设计的信任边界**：控制面被攻破本身就能下发任意"允许的"命令（这是控制
面的职责）；worker 对策略做钳制（路径锁在 work dir、网络需本机允许、超时截断），
所以控制面被攻破不能把 worker 变成通用代理。单 worker token 泄漏的影响现在限于
**它自己的租约范围**，这正是缺陷 1–3 修完后达到的性质。

## 二、逃逸后能危害物理机吗：取决于 worker 的"服务边界"

沙箱里是 `nobody`、空能力、seccomp、私有命名空间（实测：`uid 65534`、
`CapEff=0`、`Seccomp:2`、`/etc/shadow` 拒绝、`/dev/shm` 私有、无网络）。真正
要问的是：**如果连 bwrap 都被内核漏洞逃逸**，逃逸进程继承的是什么？

### 容器方案（`--privileged`）：风险最大

实测在 cgroup v2 上，容器内要跑 bwrap **必须 `--privileged`**（`seccomp/
apparmor=unconfined` 和 `--cap-add SYS_ADMIN` 都不够，bwrap 报
`Can't mount proc: Operation not permitted`）。一旦逃逸，落到的是：

```
CapEff: 000001ffffffffff     ← 全能力
主机 /dev 设备可见
```

即只剩"内核 bug"，与在物理机上直接跑不可信代码无异。

### 宿主机直跑 + systemd 加固方案（推荐，本轮已落地）：风险显著更低

把 worker 作为非 root 的 systemd 服务跑，用 unit 收紧它的边界。实测在洛杉矶
worker 上，逃逸进程看到的是：

```
CapEff: 0000000080000000   ← 仅 CAP_SETFCAP（bwrap 0.6.1 需要；0.9 可为空）
dev-block: none            ← 没有块设备
write /etc: DENIED         ← 系统树只读
read /home: DENIED         ← 家目录不可见
```

对比 `--privileged` 的 `0x1ffffffffff`，这是数量级的收缩：没有能力去读密钥、
没有块设备可挂载、系统树只读。

### 加固项与"不能加"的项（都是实测，不是照抄清单）

**要加**（`deploy/systemd/agent-sandbox-runner.service`）：
`NoNewPrivileges`、`CapabilityBoundingSet`（0.9 为空；0.6.1 仅 `CAP_SETFCAP`）、
`PrivateDevices`、`PrivateTmp`（runner 自己的 seccomp 临时文件也需要可写 /tmp）、
`ProtectSystem=strict`、`ProtectHome`、`RestrictSUIDSGID`、`LockPersonality`、
`MemoryDenyWriteExecute`、`SystemCallArchitectures=native`、`ReadWritePaths` 仅工作树。

**不能加**（实测会直接让 bwrap 起不来 → worker 静默离线）：
- `ProcSubset=pid`：隐藏 `/proc/sys/kernel/overflowuid`，bwrap 0.6.1 读它；
- `ProtectKernelTunables` / `ProtectKernelLogs`：bwrap 的 `/proc` 挂载失败；
- `RestrictNamespaces=~user`：bwrap **自己**要建用户命名空间；
- `DevicePolicy=closed`：连 `/dev/null` 都拿走，python 子进程 exec 直接失败（用
  `PrivateDevices` 代替）。

这些"坑"被写进 unit 注释，并由 `tests/test_unit_hardening.py` 固定——今后若有
人把某个破坏项加回去，测试会失败，而不是悄悄上线一个起不来的 worker。

### 加固后的可用性实测

- `doctor` 在完整加固下仍报 `sandbox usable`（本机 bwrap 0.9 与 LA bwrap 0.6.1 都验过）；
- 生产批量工作区任务在加固后的 LA worker 上全部 `done`，`uid 65534`。

## 三、结论与建议

1. **协议层**：上述 3 个缺陷是"一个被攻破的 worker 能破坏其他用户任务"的现实通道，
   已修复并线上验证。剩余协议面符合威胁模型。
2. **物理机风险**：不要在 `--privileged` 容器里跑；优先宿主机 systemd 加固直跑
   （本轮默认）。若必须用容器，物理机应专机隔离，并接受"逃逸≈全能力"的残余风险。
3. **下一步可做**（未做，按优先级）：
   - 给控制面加**按 worker 的速率限制**（防一个被控 token 刷 claim 拖垮队列）；
   - 结果回执里记录 `worker_runtime_id` 并展示在用户页面（现在只有 admin 视图有）；
   - 容器方案的替代：让宿主只暴露必要的 bwrap 能力（需要内核/cgroup 侧配合，未验证可行）。
