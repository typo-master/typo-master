# 沙箱网络隔离（2026-12-22）

前面几轮把「文件/PID/能力/命名空间」都收住了，唯一没解决的是网络：`network=True`
一直是 bwrap 的 `--share-net`，即**共享 worker 的网络命名空间**。一个克隆仓库的
代码能连上 worker 本机的回环服务（控制面 API、MySQL、Redis、SSH）。文档里写了
这个妥协，但妥协不等于安全。

本轮把它变成真正隔离：联网作业拿到**自己的网络命名空间**，出口经 slirp4netns
的用户态 NAT，宿主回环被显式拒绝。

```
worker 进程
 ├─ slirp4netns（留在 worker 的 netns，出站从这里走）
 │     └─ tap0 ── 目标 netns（空网络，只有 10.0.2/24 与 lo）
 └─ bwrap --share-net ── 作业（nobody / 空能力 / seccomp）
```

## 实现（agent-sandbox 0.9.0）

启动器分三段，都在 bwrap 之外：

1. `unshare -r`（user namespace，让后续能在里面建 netns）；
2. `unshare -n` 起一个子进程，它**先阻塞**在一个管道上；
3. slirp4netns 以 `--configure --disable-host-loopback` 接管这个子进程的 netns，
   配置成功后才放行；子进程随后 `exec bwrap --share-net`。

DNS 由启动器自己写一个 `resolv.conf`（`nameserver 10.0.2.3`，slirp 的 DNS），
打开 fd 交给 bwrap 的 `--ro-bind-data 9`。不能直接绑宿主 `/etc/resolv.conf`：
它在多数发行版是指向 `/run` 的符号链接，命名空间里那个目标不存在，bwrap 报
`Can't create file at /etc/resolv.conf`（实测）。隔离路径会把 `/etc` 重建，
只挂载 `hosts / nsswitch.conf / passwd / group / ssl / …`。

失败语义 **fail closed**：`network_isolation=True` 时，若 slirp4netns / unshare /
nsenter / `/dev/net/tun` 任一缺失，worker **拒绝联网作业**，而不是退回共享宿主
命名空间。`--share-host-network` 是显式、不推荐的退路。

## 实测（本机、洛杉矶 worker、生产队列）

| 场景 | 结果 |
|---|---|
| 隔离作业内 | `uid 65534`；`127.0.0.1:<port>`、`10.0.2.2:<port>` 均不可达 |
| 隔离作业出网 | `1.1.1.1:80` 可达；`git clone` 成功 |
| 隔离作业 DNS | `getaddrinfo('example.com')` 返回地址 |
| 同机服务（LA 实机） | Redis 6379、MySQL 3306、本机管理端口全部不可达 |
| 不隔离（旧行为） | 同端口 `REACHABLE` — 这是本轮去掉的暴露 |
| 生产闭环 | 控制面入队 → LA worker 领取 → 执行 → 回执验签 `verified: True` |

## 生产上暴露的三个真 bug（均已修复并部署）

1. **claim 与 hello 报不同的能力集。** 控制面**按 claim 请求**里的能力做路由，
   hello 只喂运维视图。两处由不同表达式构造，claim 漏了 `net-isolated`。
   后果：要求 `net-isolated` 的任务**永远排队**，一个完全能跑的 worker 在旁边
   轮询，看起来像 worker 死了。修复：一个 `_advertised_capabilities()`，两个路径
   共用；回归测试断言两个载荷完全相同。
2. **`PrivateDevices=yes` 拿掉了 `/dev/net/tun`。** 硬化的 systemd 单元默认不给
   任何设备节点，而 slirp4netns 要靠 tun 建 tap。生产表现为作业失败：
   `open("/dev/net/tun"): No such file or directory`。修复：单元用
   `BindPaths=/dev/net/tun` + `DeviceAllow=/dev/net/tun` 只放行这一个节点
   （systemd 249 实测有效）；`network_isolation_tools()` 预检缺 tun 时直接报
   "加 DeviceAllow" 的明确原因。
3. **控制面（Ubuntu 24.04）建不了 unprivileged user namespace。**
   `apparmor_restrict_unprivileged_usernames=1`，`unshare -r` 被拒；bwrap 因为有
   `/etc/apparmor.d/bwrap` profile 才能进。slirp4netns 走 `unshare`，于是控制面的
   **克隆**路径无法隔离。取舍：克隆只在"宿主支持时"请求隔离，否则**一次告警**
   （写明原因与残余暴露）后走宿主网络。理由：克隆里跑的是 `git` 本身（hooks /
   fsmonitor / sshCommand / askPass / credential helper 已在命令行禁用），不是
   任意项目代码；后者在 worker 上执行，而 worker 上是 fail-closed 隔离。

## 能力与路由

- 闭集新增 `net-isolated`（worker 侧 `capabilities.py`，控制面侧镜像同一份数据）。
- worker 只在"允许联网 **且** 本机隔离可用"时才宣告它；job 可 `requires` 它。
- 侧效果：`network` 与 `net-isolated` 是两个要求，前者只说明"能出网"，后者还
  保证"碰不到同机服务"。

## 遗留与边界

- **控制面克隆仍是宿主网络**（见 bug 3），这是平台限制而非选择。要消掉它，需要
  在 Ubuntu 24.04 上给 slirp4netns 也配 AppArmor profile，或把克隆整体挪到 worker。
- `net-isolated` 只隔离 **IP 层**可达性；`10.0.2.2` 是 slirp 网关，被
  `--disable-host-loopback` 显式拒绝（实测不可达）。仍需注意 `network=True` 的
  作业可以访问公网并外传它能读到的内容（`secret_env` 脱敏是唯一防线）。
- 生成 worker 镜像的 Dockerfile 需要同样放行 `/dev/net/tun`（容器路径已经是
  `--privileged`，因此不受影响）。
