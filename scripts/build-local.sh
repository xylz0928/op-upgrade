#!/usr/bin/env bash
# 本地闭环构建：源码 tar|ssh 同步到构建机 → 远端 nohup docker build → 本地轮询目标 tag。
# 用法：./scripts/build-local.sh [tag]   （默认 local-dev）
# 构建机地址：环境变量 OPU_BUILD_HOST，或 ./.deploy/build-host 文件（单行 user@host），二选一。
set -euo pipefail
cd "$(dirname "$0")/.."

TAG="${1:-local-dev}"

# 版本单源：VERSION = X.Y.Z，每次构建 +0.0.1（满十进位：9→进位到上一位）；
# compose 里程碑标签同步 VERSION（驱动栈重建）。
CUR_VER="$(cat VERSION 2>/dev/null || echo "")"
NEW_VER=""
if printf '%s' "$CUR_VER" | grep -qE '^[0-9]+\.[0-9]+\.[0-9]+$'; then
  MAJ="${CUR_VER%%.*}"; REST="${CUR_VER#*.}"; MIN="${REST%%.*}"; PAT="${REST#*.}"
  PAT=$((PAT + 1)); if [ "$PAT" -ge 10 ]; then PAT=0; MIN=$((MIN + 1)); fi
  if [ "$MIN" -ge 10 ]; then MIN=0; MAJ=$((MAJ + 1)); fi
  NEW_VER="${MAJ}.${MIN}.${PAT}"
  printf '%s\n' "$NEW_VER" > VERSION
  python3 - "$NEW_VER" <<'PYBUMP'
import re, pathlib, sys
v = sys.argv[1]
p = pathlib.Path("docker-compose.yml")
p.write_text(re.sub(r'(com\.op-upgrade\.milestone: ")[^"]+',
                    lambda m: m.group(1) + v, p.read_text()))
PYBUMP
  echo "==> 版本: ${CUR_VER} → ${NEW_VER}"
fi

BUILD_HOST="${OPU_BUILD_HOST:-}"
if [ -z "$BUILD_HOST" ] && [ -f .deploy/build-host ]; then
  BUILD_HOST="$(head -1 .deploy/build-host | tr -d '[:space:]')"
fi
if [ -z "$BUILD_HOST" ]; then
  echo "未指定构建机：请设置 OPU_BUILD_HOST 或写入 .deploy/build-host" >&2
  exit 1
fi
DHOST_SSH=(ssh -F /dev/null
  -o StrictHostKeyChecking=accept-new
  -o UserKnownHostsFile=/dev/null
  -o LogLevel=ERROR
  "$BUILD_HOST")

echo "==> 同步源码到构建机:~/op-upgrade/（排除 .git/.data/.pylibs/reference/.deploy）"
tar czf - \
  --exclude=.git --exclude=.data --exclude=.pylibs \
  --exclude=reference --exclude=.deploy --exclude=__pycache__ \
  . | "${DHOST_SSH[@]}" 'mkdir -p ~/op-upgrade && tar xzf - -C ~/op-upgrade'

echo "==> 远端启动构建（nohup，不挂前台）"
START=$("${DHOST_SSH[@]}" 'date +%s')
"${DHOST_SSH[@]}" "cd ~/op-upgrade && rm -f /tmp/op-upgrade-build.log && \
  nohup docker build -t op-upgrade:${TAG} . > /tmp/op-upgrade-build.log 2>&1 & echo build_started pid=\$!"

echo "==> 轮询 docker images 直到出现 op-upgrade:${TAG}（构建常需数分钟）"
for i in $(seq 1 90); do
  # 只认「新建于本轮构建开始之后」的镜像——防止把上一轮旧标签当成本轮完成（假绿）
  IMG_ISO=$("${DHOST_SSH[@]}" "docker inspect -f '{{.Created}}' op-upgrade:${TAG} 2>/dev/null" || true)
  if [ -n "$IMG_ISO" ]; then
    IMG_EPOCH=$("${DHOST_SSH[@]}" "date -d \"$IMG_ISO\" +%s 2>/dev/null" || true)
    if [ -n "$IMG_EPOCH" ] && [ "$IMG_EPOCH" -ge "$((START - 5))" ]; then
      echo "==> 完成：op-upgrade:${TAG}（镜像新建于本轮构建开始之后 ✓）"
      "${DHOST_SSH[@]}" "docker images op-upgrade:${TAG} --format '{{.Tag}} {{.Size}} {{.CreatedSince}}'"
      exit 0
    fi
  fi
  # 构建若已退出且没有产出「本轮新镜像」→ 报错（看日志尾）
  if ! "${DHOST_SSH[@]}" 'pgrep -f "docker build -t op-upgrade"' >/dev/null 2>&1; then
    IMG_ISO2=$("${DHOST_SSH[@]}" "docker inspect -f '{{.Created}}' op-upgrade:${TAG} 2>/dev/null" || true)
    IMG_EPOCH2=""
    [ -n "$IMG_ISO2" ] && IMG_EPOCH2=$("${DHOST_SSH[@]}" "date -d \"$IMG_ISO2\" +%s 2>/dev/null" || true)
    if [ -z "$IMG_EPOCH2" ] || [ "$IMG_EPOCH2" -lt "$((START - 5))" ]; then
      echo "==> 构建进程已退出但无本轮新产物，日志尾部："
      "${DHOST_SSH[@]}" 'tail -30 /tmp/op-upgrade-build.log'
      exit 1
    fi
  fi
  sleep 6
done
echo "==> 超时（9min），日志尾部："
"${DHOST_SSH[@]}" 'tail -30 /tmp/op-upgrade-build.log'
exit 1
