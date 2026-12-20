# 升级宿主 bubblewrap 到 >= 0.9（拿回 `--disable-userns`）

2026-12-21：洛杉矶 worker 的系统 bubblewrap 是 **0.6.1**（Ubuntu 22.04 / jammy），
没有 `--disable-userns`。沙箱里"进程不能再建嵌套 user namespace"此前只靠 seccomp
（拦截 `unshare` + `clone` 的命名空间位）。升级到 >= 0.9 之后，bwrap 自己会在创建
沙箱时设 `--disable-userns`，形成**第二道纵深**：即使 seccomp 规则被绕开，内核层
也会拒绝嵌套 userns。

## 为什么不能直接 apt 升级

- jammy 的 `bubblewrap` 最新只有 `0.6.1-1ubuntu0.3`。
- noble（24.04，也是控制面）的 `.deb` 是 0.9.0，但它依赖 glibc ≥ 2.39；jammy 只有
  2.35，直接装会因符号版本失败。
- 因此：**从源码构建一个静态链接的二进制**。静态二进制自带 libc，不依赖目标机
  glibc 版本，可跨发行版运行。

## 做法

```bash
# 构建机（需要 gcc/make/pkg-config、libcap-dev、libseccomp-dev，能访问 github）
deploy/build-bwrap.sh --version 0.11.0 --out /tmp/bwrap-static
# 脚本会：下载源码 → meson 配置（--disable selinux/man/tests）→ 编译对象 →
# 用 libcap.a/libseccomp.a 手动静态链接 → 验证 "statically linked" 且含
# --disable-userns，否则报错退出。

# worker
sudo install -m 0755 -o root -g root /tmp/bwrap-static /usr/local/bin/bwrap
sudo systemctl restart agent-sandbox-runner
sudo -u agentsbx agent-sandbox runner doctor    # 应显示 bwrap 0.11.0 且 usable
```

`/usr/local/bin` 在 PATH 中优先于 `/usr/bin`，所以新二进制会覆盖发行版旧的
`0.6.1`。runner 按 `bwrap` 从 PATH 解析，无需改配置。

### 脚本里的几个实测坑（已写进脚本）

1. **meson 的链接步骤必然失败**：它链 `pkg-config` 给出的 `libcap.so`，而
   `-static` 拒绝动态对象。但对象文件在那一步之前已编译好，脚本用 `.a` 手动链接，
   所以让这一步失败**不中断**脚本（`ninja ... || true` + 检查 `.o` 是否存在）。
2. **selinux 必须关**：`libselinux-dev` 没有 `.a`，是唯一无法静态链接的依赖；沙箱
   不需要 SELinux 标注。
3. **不能用 `pkg-config --static` 骗 meson**：`libcap.pc` 不声明静态变体，仍返回
   `.so`。改为手动 `gcc ... libcap.a libseccomp.a`。

## 验证（洛杉矶 worker，真实生产路径）

升级前：
```
doctor: bwrap 0.6.1 at /usr/bin/bwrap
沙箱内 unshare -Ur => 被 seccomp 拒绝（EPERM）
```

升级后：
```
doctor: bwrap 0.11.0 at /usr/local/bin/bwrap
沙箱内 unshare -Ur => Operation not permitted（bwrap --disable-userns +
                      seccomp 双重）
clone NEWPID/NEWUSER => EPERM
uid 65534
```
正常用户任务（提交项目 → 远端执行 → 回传产物）依然全部 `done`，文件与产物正常。

## 版本差异与纵深

| 宿主 | bwrap | 嵌套 userns 的防线 |
|---|---|---|
| 控制面 landui-001（24.04） | 0.9.0（apt） | `--disable-userns` + seccomp |
| LA vps-lax（22.04） | **0.11.0（本脚本静态构建）** | `--disable-userns` + seccomp |

`diagnose_report()` 现在在报告里直接给出 bwrap 版本与路径，升级是否生效一目了然。
回归测试 `tests/test_doctor.py::test_doctor_reports_bwrap_version_and_path` 固定这一点。
