#!/bin/sh
# 本地开发启动（无需容器）：./run-dev.sh [port]
set -e
cd "$(dirname "$0")"
export OPUPGRADE_DATA="${OPUPGRADE_DATA:-$PWD/.data}"
exec python3 -m uvicorn app.main:app --host 127.0.0.1 --port "${1:-8099}"
