#!/usr/bin/env bash
# 从仓库同步到 landui-001 并重启 TypoMaster。
# 用法: ./scripts/redeploy-landui-001.sh [--dry-run|-n] [源目录，默认仓库根]
#
# 不加 --dry-run 时也会先跑一遍 dry-run 打印将要删除的文件再正式同步；
# 加 --dry-run 只做这一步然后退出。
#
# --delete 很危险：少写一个 --exclude 就会删掉服务器上的运行时数据。
# 2026-12-24 因此删掉了 /opt/typomaster/data/sandbox（worker 注册表 + 队列），
# 令远端 worker 全部 401。凡是由服务自己在 /opt/typomaster 下创建、仓库里
# 没有对应目录的路径，都必须列在 RUNTIME_PATHS 里（下面有强制校验）。
set -euo pipefail

PREVIEW_ONLY=0
SRC=""
for arg in "$@"; do
  case "${arg}" in
    --dry-run|-n) PREVIEW_ONLY=1 ;;
    -*) echo "未知选项: ${arg}" >&2; exit 2 ;;
    *) SRC="${arg}" ;;
  esac
done
SRC="${SRC:-$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)}"
REMOTE="landui-001:/opt/typomaster"

# 服务器自己生成、绝不能同步也绝不能删除的路径。
RUNTIME_PATHS=(
  data
  results
  work
  agent_states
  agent_memory
  mem0_data
  logs
  .pm2
)

EXCLUDES=(
  .git
  # 服务器上的 vibe-anchor goal 状态是它自己的运行数据，内容与本地不同；
  # 同步会把它覆盖成本地版本，--delete 会直接删掉。
  .vibe-anchor
  venv311
  venv-prod
  node_modules
  __pycache__
  .pytest_cache
  .translation_cache
  config.yml
  .env
  dist
  deploy
  '*.log'
)

ARGS=()
for path in "${EXCLUDES[@]}"; do
  ARGS+=("--exclude=${path}")
done
for path in "${RUNTIME_PATHS[@]}"; do
  ARGS+=("--exclude=${path}")
done

# 硬校验：任何一个运行时路径没进排除列表，就不许执行（否则 --delete 会删它）。
required=("data" "results" "work")
for path in "${required[@]}"; do
  found=0
  for arg in "${ARGS[@]}"; do
    [[ "${arg}" == "--exclude=${path}" ]] && found=1 && break
  done
  if [[ "${found}" -eq 0 ]]; then
    echo "拒绝执行：运行时路径 ${path}/ 没有在排除列表里，--delete 会删掉它。" >&2
    exit 1
  fi
done

echo "== 先看会删什么（dry-run）=="
rsync -az --delete --dry-run --itemize-changes "${ARGS[@]}" "${SRC}/" "${REMOTE}/" \
  | grep -E '^\*deleting' || echo "(无删除项)"

if [[ "${PREVIEW_ONLY}" -eq 1 ]]; then
  echo "== --dry-run：到此为止，未做任何改动 =="
  exit 0
fi

echo "== 正式同步 =="
rsync -az --delete "${ARGS[@]}" "${SRC}/" "${REMOTE}/"

echo "== 重启 typomaster =="
ssh landui-001 "systemctl restart typomaster"
