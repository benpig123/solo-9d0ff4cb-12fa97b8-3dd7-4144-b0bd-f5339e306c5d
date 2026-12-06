#!/usr/bin/env bash
# 验收入库（intake）真实 HTTP 实测编排：
#   1) 启动 3 个真实 uvicorn 进程：
#        demo    :18090  样盘验收入库 + 同名换件风暴（cap=100，收件/库在 work/demo）
#        collide :18091  8 并发同一来件 GUID 撞号（cap=100，work/collide）
#        cap     :18092  MAX_TOTAL_COPIES=5，种子 + 验收/生成混合并发共用上限（work/cap）
#   2) 运行 tests/intake_live.py（httpx 走真实 TCP，40+ 项断言）
#   3) 用系统 util-linux blkid 独立交叉核对入库副本的 PTUUID（原磁盘 GUID）
#   4) 自动清理服务器进程
#
# 用法：bash scripts/run_intake_check.sh
# 可覆盖：WORKDIR=/tmp/xxx PYTHON=python3 bash scripts/run_intake_check.sh
set -u

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
WORK="${WORKDIR:-/tmp/gpt-intake-live}"
PY="${PYTHON:-python3}"

# 本机无系统级 fastapi 时，复用 bootstrap 安装的依赖树（--target 目录或旧的 /tmp/pyhome）
for SITE in /tmp/pylibs /tmp/pyhome/.local/lib/python3.11/site-packages; do
  if [ -d "$SITE" ]; then
    export PYTHONPATH="$SITE${PYTHONPATH:+:$PYTHONPATH}"
  fi
done

mkdir -p "$WORK"
rm -rf "$WORK/demo" "$WORK/collide" "$WORK/cap" "$WORK/swap"
for d in demo collide cap; do
  mkdir -p "$WORK/$d/inbox" "$WORK/$d/copies"
done
mkdir -p "$WORK/swap"

PIDS=()
start_server () {
  local name="$1" port="$2" inbox="$3" store="$4" cap="$5"
  echo "== 启动 intake server[$name] 127.0.0.1:$port inbox=$inbox store=$store cap=$cap =="
  (
    cd "$REPO_ROOT"
    export MASTER_RAW_PATH="$REPO_ROOT/data/sample-master.raw" \
           INBOX_DIR="$inbox" \
           COPY_STORE_DIR="$store" \
           MAX_RANGE_BYTES=67108864 \
           MAX_BATCH=16 \
           MAX_TOTAL_COPIES="$cap"
    # exec 让子 shell 被 uvicorn 替换，$! 即服务 PID，便于 trap 精确清理
    exec "$PY" -m uvicorn app.main:app --host 127.0.0.1 --port "$port" \
      >"$WORK/server-$name.log" 2>&1
  ) &
  PIDS+=("$!")
}

start_server demo    18090 "$WORK/demo/inbox"    "$WORK/demo/copies"    100
start_server collide 18091 "$WORK/collide/inbox" "$WORK/collide/copies" 100
start_server cap     18092 "$WORK/cap/inbox"     "$WORK/cap/copies"     5

cleanup () {
  echo "== 清理 intake 服务器进程 =="
  for p in "${PIDS[@]:-}"; do kill "$p" 2>/dev/null || true; done
  sleep 1
  for p in "${PIDS[@]:-}"; do kill -9 "$p" 2>/dev/null || true; done
}
trap cleanup EXIT

wait_healthy () {
  local port="$1" tries=100
  for _ in $(seq 1 "$tries"); do
    if "$PY" -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:$port/healthz', timeout=2)" 2>/dev/null; then
      echo "server :$port healthy"
      return 0
    fi
    sleep 0.5
  done
  echo "ERROR: server :$port 未就绪，日志末尾："
  tail -n 40 "$WORK"/server-*.log 2>/dev/null
  return 1
}

echo "== [1/3] 等待三个服务就绪 =="
for port in 18090 18091 18092; do wait_healthy "$port" || exit 1; done

echo "== [2/3] 运行验收入库真实 HTTP 实测（验收 / 同名换件 / 并发撞号 / 共用上限） =="
set +e
"$PY" "$REPO_ROOT/tests/intake_live.py" \
  --demo-url http://127.0.0.1:18090 \
  --collide-url http://127.0.0.1:18091 \
  --cap-url http://127.0.0.1:18092 \
  --workdir "$WORK" \
  --sample-master "$REPO_ROOT/data/sample-master.raw" \
  2>&1 | tee "$WORK/intake-live-output.txt"
RC=${PIPESTATUS[0]}
set -e

echo "== [3/3] blkid 独立交叉核对入库副本的 GPT PTUUID（原磁盘 GUID） =="
{
  echo "# blkid demo copy-0001.raw（场景1 样盘验收入库，期望 PTUUID=ec1f5926-84d2-5e91-bbb0-42cb1098b776）"
  blkid -p -o export "$WORK/demo/copies/copy-0001.raw" 2>&1 | grep -E '^(PTTYPE|PTUUID)=' || true
  echo "# blkid collide copy-0001.raw（场景3a 并发撞号胜出副本，期望 PTUUID=c011de00-0000-4000-8000-000000000001）"
  blkid -p -o export "$WORK/collide/copies/copy-0001.raw" 2>&1 | grep -E '^(PTTYPE|PTUUID)=' || true
  echo "# blkid cap copy-0001.raw（场景3b 上限种子，期望 PTUUID=5eed0001-0000-4000-8000-000000000001）"
  blkid -p -o export "$WORK/cap/copies/copy-0001.raw" 2>&1 | grep -E '^(PTTYPE|PTUUID)=' || true
  echo "# .staging 残留文件数（三个库都应为 0）"
  find "$WORK/demo/copies/.staging" "$WORK/collide/copies/.staging" "$WORK/cap/copies/.staging" -type f 2>/dev/null | wc -l
  echo "# 副本文件清单"
  for d in demo collide cap; do
    ls -1 "$WORK/$d/copies"/copy-*.raw 2>/dev/null | sed "s#$WORK/##"
  done
} | tee "$WORK/blkid-check.txt"

echo "== intake 实测退出码=$RC；日志：$WORK/server-demo.log / server-collide.log / server-cap.log =="
exit "$RC"
