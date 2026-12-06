#!/usr/bin/env bash
# 本地真实 HTTP 实测编排：
#   1) 生成故障夹具（坏主表 / 双坏 / 不一致）
#   2) 启动 4 个 uvicorn 实例（不同母盘、不同副本目录、不同端口）
#   3) 运行 tests/e2e_http.py：两份副本分段读取、GUID 核对、range/download 重叠、拒绝路径
#   4) 自动清理服务器进程
#
# 用法：bash scripts/run_live_check.sh
# 可覆盖：WORKDIR=/tmp/xxx PYTHON=python3 bash scripts/run_live_check.sh
set -u

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
WORK="${WORKDIR:-/tmp/gpt-dr-live}"
PY="${PYTHON:-python3}"

# 本机无系统级 fastapi 时，复用 get-pip 安装到 /tmp/pyhome 的用户站点
SITE="/tmp/pyhome/.local/lib/python3.11/site-packages"
if [ -d "$SITE" ]; then
  export PYTHONPATH="$SITE${PYTHONPATH:+:$PYTHONPATH}"
  export HOME="${HOME:-/tmp/pyhome}"
fi

mkdir -p "$WORK"
rm -rf "$WORK/fixtures" "$WORK/store-main" "$WORK/store-bad" \
       "$WORK/store-bothbad" "$WORK/store-incons"

echo "== [1/4] 生成故障夹具 =="
"$PY" "$REPO_ROOT/scripts/make_fixtures.py" --outdir "$WORK/fixtures" > "$WORK/fixtures.json" 2>&1 \
  || { echo "夹具生成失败："; cat "$WORK/fixtures.json"; exit 1; }
echo "夹具目录：$WORK/fixtures"
ls -1 "$WORK/fixtures"/*.raw

PIDS=()
start_server () {
  local name="$1" port="$2" master="$3" store="$4"
  echo "== 启动 server[$name] 127.0.0.1:$port master=$master =="
  (
    cd "$REPO_ROOT"
    export MASTER_RAW_PATH="$master" \
           COPY_STORE_DIR="$store" \
           MAX_RANGE_BYTES=67108864 \
           MAX_BATCH=16
    # exec 让子 shell 被 uvicorn 替换，$! 即服务 PID，便于 trap 精确清理
    exec "$PY" -m uvicorn app.main:app --host 127.0.0.1 --port "$port" \
      >"$WORK/server-$name.log" 2>&1
  ) &
  PIDS+=("$!")
}

start_server main         18080 "$REPO_ROOT/data/sample-master.raw"          "$WORK/store-main"
start_server bad-primary  18081 "$WORK/fixtures/bad-primary-header.raw"      "$WORK/store-bad"
start_server both-bad     18082 "$WORK/fixtures/both-bad.raw"                 "$WORK/store-bothbad"
start_server inconsistent 18083 "$WORK/fixtures/inconsistent.raw"             "$WORK/store-incons"

cleanup () {
  echo "== 清理服务器进程 =="
  for p in "${PIDS[@]:-}"; do kill "$p" 2>/dev/null || true; done
  sleep 1
  for p in "${PIDS[@]:-}"; do kill -9 "$p" 2>/dev/null || true; done
}
trap cleanup EXIT

wait_healthy () {
  local port="$1" tries=80
  for _ in $(seq 1 "$tries"); do
    if "$PY" -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:$port/healthz', timeout=2)" 2>/dev/null; then
      echo "server :$port healthy"
      return 0
    fi
    sleep 0.5
  done
  echo "ERROR: server :$port 未就绪，日志末尾："
  tail -n 30 "$WORK"/server-*.log 2>/dev/null
  return 1
}

echo "== [2/4] 等待服务就绪 =="
for port in 18080 18081 18082 18083; do wait_healthy "$port" || exit 1; done

echo "== [3/4] 运行 HTTP 端到端实测 =="
set +e
"$PY" "$REPO_ROOT/tests/e2e_http.py" \
  --main-url http://127.0.0.1:18080 \
  --bad-url http://127.0.0.1:18081 \
  --bothbad-url http://127.0.0.1:18082 \
  --inconsistent-url http://127.0.0.1:18083 \
  --workdir "$WORK" \
  --good-master "$REPO_ROOT/data/sample-master.raw" \
  --bad-master "$WORK/fixtures/bad-primary-header.raw"
RC=$?
set -e

echo "== [4/4] 实测结束，e2e 退出码=$RC =="
echo "服务器日志：$WORK/server-main.log / server-bad-primary.log / server-both-bad.log / server-inconsistent.log"
exit "$RC"
