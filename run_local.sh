#!/usr/bin/env bash
# 无 Docker 时的本地启动脚本（开发/实测用）。
# 优先使用系统 Python；若缺少 fastapi，尝试复用 /tmp/pyhome 下的用户站点。
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")"

if ! python3 -c 'import fastapi, uvicorn' 2>/dev/null; then
  SITE="/tmp/pyhome/.local/lib/python3.11/site-packages"
  if [ -d "$SITE" ]; then
    export PYTHONPATH="$SITE${PYTHONPATH:+:$PYTHONPATH}"
    export HOME="/tmp/pyhome"
  fi
fi

export MASTER_RAW_PATH="${MASTER_RAW_PATH:-$PWD/data/sample-master.raw}"
export INBOX_DIR="${INBOX_DIR:-$PWD/data/inbox}"
export COPY_STORE_DIR="${COPY_STORE_DIR:-$PWD/data/copies}"
exec python3 -m uvicorn app.main:app --host "${HOST:-0.0.0.0}" --port "${PORT:-8000}"
