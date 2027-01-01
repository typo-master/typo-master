# TypoMaster 线上部署（landui-001 + 阿里云 CDN）

## 拓扑

```
用户 → https://typomaster.myaigchub.cn      （前端）
     → https://typomaster-api.myaigchub.cn  （API）
   → 阿里云 CDN（回源 43.228.79.80:443，复用 *.myaigchub.cn 证书）
   → landui-001 sslh(:443 → nginx 12443)
   → nginx vhost typomaster.myaigchub.cn / typomaster-api.myaigchub.cn
   → 前端静态 /var/www/typomaster-web；API 反代 127.0.0.1:50120
```

## 服务器组件

| 项 | 值 |
|---|---|
| 代码 | `/opt/typomaster`（rsync 同步，不含 venv/数据） |
| Python | `/opt/typomaster/venv-prod`（Python 3.12，requirements-prod.txt） |
| 服务 | systemd `typomaster.service`，127.0.0.1:50120 |
| 环境变量 | `/opt/typomaster/deploy/typomaster.env`（0600） |
| 前端产物 | `/var/www/typomaster-web`（构建时 `VITE_API_BASE_URL=https://typomaster-api.myaigchub.cn`） |
| nginx | `/etc/nginx/sites-available/typomaster.myaigchub.cn` |
| MySQL | 物理机 127.0.0.1:3306，库 `typomaster`，用户 `typomaster` |

## 日常操作

```bash
ssh landui-001 systemctl status typomaster
ssh landui-001 journalctl -u typomaster -n 50 --no-pager
ssh landui-001 tail -n 100 /var/log/typomaster.out
```

改代码后：

```bash
# 1. 同步代码（在仓库根目录）
rsync -az --delete --exclude=.git/ --exclude=venv311/ --exclude=venv-prod/ \
  --exclude=node_modules/ --exclude=agent_states/ --exclude=agent_memory/ \
  --exclude=__pycache__/ --exclude=.pm2/ --exclude=config.yml --exclude=.env \
  --exclude=mem0_data/ --exclude=work/ --exclude=dist/ --exclude=deploy/ --exclude=*.log \
  --exclude=data/ --exclude=results/ --exclude=.pytest_cache/ --exclude=.translation_cache/ \
  ./ landui-001:/opt/typomaster/
# 2. 改前端后重建并上传
cd app/frontend && VITE_API_BASE_URL=https://typomaster-api.myaigchub.cn npm run build
rsync -az dist/ landui-001:/var/www/typomaster-web/
# 3. 重启
ssh landui-001 systemctl restart typomaster
```

## 沙箱代码位置（2026-12-17 起）

沙箱层已拆成独立仓库 `github.com/typo-master/agent-sandbox`，本仓库的
`src/agent_framework/sandbox.py` 只是一个 re-export shim。服务器上需要安装它：

```bash
# 仓库外安装（生产）
rsync/tar 投送源码到 /opt/agent-sandbox，然后
/opt/typomaster/venv-prod/bin/pip install /opt/agent-sandbox
# 本地开发
pip install -e ../agent-sandbox   # 即 ~/github/typo-master/agent-sandbox
```

`agent-sandbox` 同时提供 **runner**：一台可跑在任意机器（含境外 VPS）上的
worker，只做出站轮询，领取任务后在本地 bwrap 里执行并回传。
见该仓库 `docs/RUNNER.md` / `docs/SECURITY.md` / `docs/DEPLOY.md`。
洛杉矶 vps-lax 已按 docs/DEPLOY.md 装好并实测通过。

## 沙箱运行前提（一次性）

工具子进程沙箱（bubblewrap）要求三件事同时成立，任何一件不满足
`sandbox.available()` 就是 False，`TYPOMASTER_SANDBOX_MODE=error` 下克隆/测试会 fail-closed：

1. **可写工作目录**：`REPOS_DIR` 等必须落在服务用户可写的路径。`typomaster.env`：

   ```
   TYPOMASTER_DATA_DIR=/opt/typomaster/data
   TYPOMASTER_REPOS_DIR=/opt/typomaster/data/repos
   TYPOMASTER_RESULTS_DIR=/opt/typomaster/src/results
   AGENT_WORK_DIR=/opt/typomaster/work
   ```

   且 `chown -R typomaster:typomaster /opt/typomaster/data/repos`（`ProjectRoot` 修正后
   `data/repos` 落在仓库根，不再是 `src/data/repos`；`ReadWritePaths` 已覆盖 `work`/`data`）。

2. **bwrap 的 AppArmor profile**：Ubuntu 24.04 的 `apparmor_restrict_unprivileged_userns=1`
   会给任何 unconfined 进程创建 user namespace 时叠加一个拒绝 capability、拒绝写
   `uid_map` 的 profile，bwrap 因此直接失败。本机已放 `/etc/apparmor.d/bwrap`（profile
   `bwrap`，`userns`/`capability`/`mount` 全允许、exec 用 `ix` 继承），`apparmor.service`
   开机加载，`typomaster.service` 的 `After=` 已包含它。新建机器需：

   ```bash
   sudo tee /etc/apparmor.d/bwrap >/dev/null <<'EOF'
   abi <abi/4.0>,
   include <tunables/global>
   profile bwrap /usr/bin/bwrap flags=(attach_disconnected, mediate_deleted) {
     include <abstractions/base>
     userns, capability, network, signal, unix, dbus, ptrace, mqueue,
     mount, umount, pivot_root,
     /{,**} rwlkmix,
     /proc/*/setgroups w, /proc/*/uid_map w, /proc/*/gid_map w,
     /{bin,usr/bin,sbin,usr/sbin}/** ix,
     include if exists <local/bwrap>
   }
   EOF
   sudo apparmor_parser -r -W /etc/apparmor.d/bwrap
   ```

   兜底：若 profile 未装，可 `sysctl -w kernel.apparmor_restrict_unprivileged_userns=0`
   （持久化写 `/etc/sysctl.d/`），但这是**全局放宽**，优先用 profile。

3. **unit 允许 user namespace**：`typomaster.service` 原为 `RestrictNamespaces=true`，
   会直接挡住 bwrap（实测 `bwrap: No permissions to create new namespace`）。已改为
   `RestrictNamespaces=~user`（只放开 user，mount/pid/net 等仍禁；沙箱自己也用
   `--unshare-all` 建新命名空间，不需要宿主特权）。

验证：

```bash
ssh landui-001 'sudo setpriv --reuid=typomaster --regid=typomaster --clear-groups \
  env HOME=/tmp /opt/typomaster/venv-prod/bin/python -c \
  "import sys;sys.path.insert(0,\"/opt/typomaster\");from src.agent_framework.sandbox import available;print(available())"'
```

`True` 且沙箱内 `id` 为 `nobody` 即正常（服务身份是 typomaster，沙箱内仍映射 nobody）。


## GitHub OAuth 配置（必须手工完成一次）

OAuth App 无法通过 API 创建/修改回调，需在 GitHub 网页操作：

1. https://github.com/settings/applications/new
2. Application name: `TypoMaster`
3. Homepage URL: `https://typomaster.myaigchub.cn`
4. Authorization callback URL: `https://typomaster.myaigchub.cn/auth/callback`
   （OAuth App **只能配一个回调**；GitHub App 才支持多个）
5. 把 Client ID / Client Secret 写入 `typomaster.env` 的
   `GITHUB_CLIENT_ID` / `GITHUB_CLIENT_SECRET`，然后
   `systemctl restart typomaster`

## 已知限制

- 生产环境**未安装 pycorrector**（需 kenlm 等 C 扩展）。中文纠错退化为不做，
  英文走 pyspellchecker；`spell_tools` 已改为可选导入，不影响启动。
- OAuth `state` 防重放是**进程内存**实现，多实例部署需换 Redis。
- CDN 缓存策略默认；如需静态资源长缓存，在阿里云控制台按扩展名配置。
