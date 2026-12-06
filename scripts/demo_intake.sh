#!/usr/bin/env bash
# 从 /docs 用随仓样盘演示“异地 RAW 灾备盘按收件文件名验收入库”的完整 curl 流程。
#
# 前置：已用 `docker compose up --build` 启动服务（默认 http://localhost:8080），
#       或本地 `bash run_local.sh`（默认 8000，可用 BASE_URL=http://localhost:8000 覆盖）。
# 本脚本在宿主机仓库的 data/inbox（= 容器内 /app/data/inbox，同一绑定卷）中
# 整份投递样盘并原子改名，然后调用验收入库 API、核对原 PARTUUID、下载比对、
# 删除来件后再次读回，最后用 blkid 交叉验证 PTUUID。
#
# 用法：bash scripts/demo_intake.sh [BASE_URL]
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
BASE_URL="${1:-${BASE_URL:-http://localhost:8080}}"
INBOX="$REPO_ROOT/data/inbox"
STORE="$REPO_ROOT/data/copies"
NAME="offsite-dr-sample.raw"
WORK="$(mktemp -d /tmp/demo-intake-XXXXXX)"
trap 'rm -rf "$WORK"' EXIT

echo "== 服务健康检查：$BASE_URL/healthz =="
curl -fsS --retry 10 --retry-delay 1 --retry-connrefused "$BASE_URL/healthz" \
  | python3 -m json.tool

mkdir -p "$INBOX"
echo
echo "== [1] 模拟异地整份投递：样盘 -> data/inbox/$NAME（临时文件 + 原子 rename） =="
cp "$REPO_ROOT/data/sample-master.raw" "$INBOX/.$NAME.tmp"
mv -f "$INBOX/.$NAME.tmp" "$INBOX/$NAME"
ls -l "$INBOX/$NAME"

echo
echo "== [2] GET /api/v1/inbox 查看收件目录 =="
curl -fsS "$BASE_URL/api/v1/inbox" | python3 -m json.tool

echo
echo "== [3] POST /api/v1/intake/$NAME 验收入库（Swagger /docs 中等价 Try it out） =="
RESP="$WORK/intake.json"
curl -fsS -X POST "$BASE_URL/api/v1/intake/$(python3 -c 'import urllib.parse,sys;print(urllib.parse.quote(sys.argv[1]))' "$NAME")" \
  -H 'Accept: application/json' -o "$RESP"
python3 -m json.tool "$RESP"
COPY_NO="$(python3 -c 'import json;print(json.load(open("'$RESP'"))["copy_no"])')"
echo ">> 入库副本号：$COPY_NO"

echo
echo "== [4] 按副本号读磁盘 GUID@568 与三个分区原 PARTUUID 偏移，解码核对 =="
python3 - "$BASE_URL" "$COPY_NO" "$WORK" <<'PY'
import json, sys, urllib.request, uuid
base, no, work = sys.argv[1], sys.argv[2], sys.argv[3]
meta = json.load(urllib.request.urlopen(f"{base}/api/v1/copies/{no}"))
def read(off, length):
    with urllib.request.urlopen(f"{base}/api/v1/copies/{no}/range?offset={off}&length={length}") as r:
        return r.read()
disk = uuid.UUID(bytes_le=read(568, 16))
print(f"磁盘 GUID@568  = {disk}   元数据 = {meta['disk_guid']}   一致={str(disk).upper()==meta['disk_guid'].upper()}")
for p in meta["partitions"]:
    u = uuid.UUID(bytes_le=read(p["unique_guid_offset"], 16))
    print(f"slot{p['slot']} {p['name']:<8} PARTUUID@{p['unique_guid_offset']} = {u}  一致={str(u).upper()==p['unique_guid'].upper()}")
PY

echo
echo "== [5] GET /api/v1/copies/$COPY_NO/verify 主备 GPT 自检 =="
curl -fsS "$BASE_URL/api/v1/copies/$COPY_NO/verify" | python3 -c 'import json,sys; d=json.load(sys.stdin); print("overall_valid=",d["overall_valid"]," arrays_identical=",d["arrays_identical"])'

echo
echo "== [6] 整盘下载并与随仓样盘逐字节比对 =="
curl -fsS "$BASE_URL/api/v1/copies/$COPY_NO/download" -o "$WORK/copy.raw"
SRC_SHA="$(sha256sum "$REPO_ROOT/data/sample-master.raw" | awk '{print $1}')"
CPY_SHA="$(sha256sum "$WORK/copy.raw" | awk '{print $1}')"
echo "sample sha256 = $SRC_SHA"
echo "copy   sha256 = $CPY_SHA"
[ "$SRC_SHA" = "$CPY_SHA" ] && echo "DOWNLOAD-MATCH-OK" || { echo "哈希不一致"; exit 1; }

echo
echo "== [7] 删除收件来件（模拟来件被清理），再次下载读回 =="
rm -f "$INBOX/$NAME"
curl -fsS "$BASE_URL/api/v1/inbox" | python3 -c 'import json,sys; print("inbox count =", json.load(sys.stdin)["count"])'
curl -fsS "$BASE_URL/api/v1/copies/$COPY_NO/download" -o "$WORK/copy-after-delete.raw"
cmp "$WORK/copy.raw" "$WORK/copy-after-delete.raw" && echo "READBACK-AFTER-INBOX-DELETE-OK"

echo
echo "== [8] 系统 blkid 独立核对库内副本 PTUUID（应等于样盘原磁盘 GUID） =="
STORE_FILE="$STORE/copy-$(printf '%04d' "$COPY_NO").raw"
if command -v blkid >/dev/null 2>&1 && [ -f "$STORE_FILE" ]; then
  blkid -p -o export "$STORE_FILE" | grep -E '^(PTTYPE|PTUUID)=' || true
else
  echo "（宿主机无 blkid 或库文件不在 $STORE_FILE，跳过；容器内可用 docker compose exec gpt-dr-copy ...）"
fi

echo
echo "== 演示完成 =="
echo "Swagger 文档：$BASE_URL/docs （在 /api/v1/intake/{filename} 上 Try it out）"
echo "值班控制台：$BASE_URL/demo （③ 异地来件验收入库面板）"
echo "副本详情：  $BASE_URL/api/v1/copies/$COPY_NO"
