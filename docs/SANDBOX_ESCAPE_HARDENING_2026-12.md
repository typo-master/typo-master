# 沙箱逃逸防护：内核攻击面收敛（2026-12-20）

目标：**不可信代码不能逃出沙箱危害物理机/虚拟机**。这里的攻击者 = 沙箱里正在
跑的任意项目代码。方法：写攻击探针（真实 syscall、真实 `/proc`、真实 `/dev`），
在本机 bwrap 0.9 与洛杉矶 bwrap 0.6.1 的沙箱里跑，逐项确认哪条路能出去，然后补点。

## 关键差异：bwrap 0.6.1 没有 `--disable-userns`

- 本机 bwrap 0.9：`--disable-userns` 让沙箱内 `unshare -Ur` 直接失败。
- 洛杉矶（Ubuntu 22.04）bwrap 0.6.1：**没有这个选项**，且 `kernel.unprivileged_userns_clone=1`。
  嵌套 user namespace 是已知提权类漏洞的第一跳。当时唯一的防线是 seccomp 拦 `unshare`。

## 发现并修复的真实缺口

探针在沙箱内直接调用 `clone(2)`：

```
clone(CLONE_NEWPID)   => ret=3   ← 成功！seccomp 没拦 clone
clone(CLONE_NEWUSER)  => EPERM
unshare(CLONE_NEWUSER)=> EPERM
```

`unshare` 被拒，但 **`clone` 可带任意命名空间 flag 建新命名空间**——PID namespace
里再套 PID namespace、mount namespace 等都是内核已知提权路径。

### 修复（`agent_sandbox/sandbox.py`，0.8.1）

1. **`clone` 按 flag 过滤**：任一命名空间位（NEWNS/NEWCGROUP/NEWUTS/NEWIPC/
   NEWUSER/NEWPID/NEWNET）置位 → EPERM；fork/thread/vm 等正常 flags 不受影响。
   libseccomp 没有「masked 不等于」，所以**每个命名空间位单独一条
   `SCMP_CMP_MASKED_EQ(bit, bit)` 规则**（匹配「该位为 1」，与其他位无关）。
2. **`clone3` 返回 `ENOSYS(38)` 而不是 EPERM**：glibc 的 `pthread_create` 只在
   clone3 返回 ENOSYS 时才回退到 `clone(2)`。最初返回 EPERM 导致
   `RuntimeError: can't start new thread`（实测踩到）。回退到 clone 后，命名空间
   flag 在那里被第 1 条拦住。
3. **扩充 deny 列表**：`iopl`/`ioperm`（端口 I/O）、`vhangup`、`acct`、`quotactl`、
   `sethostname`/`setdomainname`、`mknod`/`mknodat`。
4. **命名空间掩码用内核真实常量**：初稿把 `0x80000000` 当 CLONE_NEWPID（它其实
   是 CLONE_IO），且漏了真正的 NEWPID `0x20000000`。已按 `linux/sched.h` 逐位核对。

### 修完后的实测（本机沙箱内）

全部 EPERM：

```
clone NEWPID/NEWUSER/NEWNS/NEWNET/NEWIPC/NEWUTS/NEWCGROUP
unshare NEWPID/NEWUSER
iopl / ioperm / vhangup / acct / quotactl / sethostname / setdomainname / swapon
mknod / mknodat / kexec_load / init_module / finit_module / delete_module
bpf / perf_event_open / io_uring_setup / userfaultfd / ptrace / keyctl
open_by_handle_at / process_vm_readv / mount / umount2 / pivot_root / setns
```

正常功能仍在：

```
thread: OK / multiprocess: OK / git / python3 / sh 全部可跑
```

## 其余加固（此前几轮已落地，本轮的探针确认仍然有效）

- 身份：沙箱内 `uid 65534`、`CapEff=0`（空能力集）。
- `setns`、`pivot_root`、`mount`、`open_by_handle_at` 全 EPERM。
- 宿主以非 root 用户跑；systemd unit 丢全部能力（0.9）或仅 `CAP_SETFCAP`（0.6.1）、
  `PrivateDevices`（无块设备）、`ProtectSystem`/`Home`。逃逸落到
  `CapEff=0x80000000`（仅 SETFCAP），而非 privileged 容器的 `0x1ffffffffff`。
- `/dev`：无 `/dev/mem`、`/dev/kmem`、`/dev/port`、`/dev/kmsg`、`/dev/cpu/*/msr`、
  `/dev/tty0`、`/dev/sg*`、`/dev/uinput`；`/dev/shm` 是私有 tmpfs。
- `/proc`：`core_pattern`/`modprobe` 只读；`/proc/kcore` 不可读；`/proc/kallsyms`
  返回 0（`kptr_restrict`）。
- `/sys`：沙箱内不可见（`/sys/kernel` 不存在）。
- seccomp 在 LA 上确实装了过滤器（`Seccomp: 2`、`Seccomp_filters: 1`、存在 .bpf 文件）。

## 部署

- `agent-sandbox 0.8.1` 已装到 LA worker 与控制面；LA worker 重启后 `active`。
- 回归测试：`tests/test_sandbox.py::test_seccomp_blocks_namespace_creation_but_keeps_threads`。
- 全量：agent-sandbox 69 passed。

## 残余风险（诚实记录）

1. **内核漏洞本身**：以上只收窄可达面；用户命名空间里的内核 bug 仍可能逃逸。
   缓解：保持宿主内核打补丁；生产优先「宿主机直跑 + systemd 丢能力」而非
   `--privileged` 容器。
2. **`network=False` 依赖**：若把 `network` 打开，沙箱与宿主共享网络命名空间（可触
   宿主 loopback），应尽量只在无敏感同机服务的机器上开。
3. **bwrap 版本差异**：0.9 用 `--disable-userns`；0.6.1 靠 seccomp。升级宿主到 0.9+
   会多一层纵深。
4. **未覆盖的 syscall**：探针覆盖高价值项，不是全量白名单。项目构建/测试需要的
   syscall 很多，全白名单会误伤；目前是「黑名单 + clone flag 过滤 + 内核能力/设备/
   命名空间边界」的组合。
