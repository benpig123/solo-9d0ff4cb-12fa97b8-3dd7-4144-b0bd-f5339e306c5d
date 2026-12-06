#!/usr/bin/env python3
"""对已通过 uvicorn 启动的服务做真实 HTTP 端到端实测。

覆盖题目要求的关键路径：
  1. 完好样盘服务：生成两份副本 -> 按副本号分段读取磁盘/分区 GUID 核对编号；
  2. 分段读取与整盘下载（含 Range/206）的重叠字节逐字节一致；
  3. 坏主表（主头 CRC 失败、备份完好）-> 以备份重建，两份副本均自检通过；
  4. 两份都坏 -> 409 拒绝并给出双方原因；
  5. 两份都有效但不一致 -> 409 拒绝并给出差异定位。

由 scripts/run_live_check.sh 启动 4 个 uvicorn 实例后调用本脚本。
"""

from __future__ import annotations

import argparse
import hashlib
import sys
import uuid
from pathlib import Path

import httpx

CHECKS: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> bool:
    CHECKS.append((name, bool(ok), detail))
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail else ""))
    return bool(ok)


def gpt_bytes_to_uuid(raw: bytes) -> uuid.UUID:
    return uuid.UUID(bytes_le=raw)


def sha(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def wait_healthy(base: str, timeout: float = 30.0) -> None:
    import time

    deadline = time.time() + timeout
    last = ""
    while time.time() < deadline:
        try:
            r = httpx.get(f"{base}/healthz", timeout=2)
            if r.status_code == 200:
                print(f"  服务就绪：{base} ({r.json().get('status')})")
                return
            last = f"HTTP {r.status_code}"
        except Exception as exc:  # noqa: BLE001
            last = f"{type(exc).__name__}: {exc}"
        time.sleep(0.5)
    raise RuntimeError(f"服务未就绪 {base}: {last}")


def get_range(client: httpx.Client, copy_no: int, offset: int, length: int) -> httpx.Response:
    return client.get(
        f"/api/v1/copies/{copy_no}/range",
        params={"offset": offset, "length": length},
    )


def scenario_good_main(base: str, good_master: Path, main_store: Path) -> None:
    print("\n=== 场景 A：完好样盘 -> 生成两份副本 -> 分段读取核对编号 + 重叠一致性 ===")
    with httpx.Client(base_url=base, timeout=60.0) as cli:
        wait_healthy(base)

        h = cli.get("/healthz").json()
        check("A0 healthz 正常且约束为 512/128/128",
              h["status"] == "ok" and h["constraints"]["sector_size"] == 512
              and h["constraints"]["max_partition_entries"] == 128
              and h["constraints"]["partition_entry_size"] == 128,
              f"copy_count={h['copy_count']}")

        m = cli.get("/api/v1/master").json()
        check("A1 母盘主备均有效且裁决 both-consistent",
              m["master"]["primary"]["valid"] and m["master"]["backup"]["valid"]
              and m["adjudication"]["decision"] == "generate"
              and m["adjudication"]["mode"] == "both-consistent",
              m["adjudication"]["message"][:80])
        check("A2 样盘含 3 个分区（含中文名）",
              len(m["partitions"]) == 3 and m["partitions"][0]["name"] == "灾备主数据",
              ",".join(p["name"] for p in m["partitions"]))

        r = cli.post("/api/v1/copies", json={"count": 2, "note": "live-check"})
        check("A3 POST /copies count=2 返回 201", r.status_code == 201, f"HTTP {r.status_code}")
        if r.status_code != 201:
            print(r.text[:500])
            return
        copies = r.json()["copies"]
        check("A4 副本号为 1、2", [c["copy_no"] for c in copies] == [1, 2])
        c1, c2 = copies
        check("A5 两份副本磁盘 GUID 相互独立", c1["disk_guid"] != c2["disk_guid"],
              f"#{c1['copy_no']}={c1['disk_guid']} / #{c2['copy_no']}={c2['disk_guid']}")
        master_disk_guid = m["master"]["primary"]["header"]["disk_guid"]
        check("A6 副本磁盘 GUID 均不同于母盘",
              c1["disk_guid"] != master_disk_guid and c2["disk_guid"] != master_disk_guid,
              f"master={master_disk_guid}")

        local_master = good_master.read_bytes()

        for c in copies:
            n = c["copy_no"]
            v = cli.get(f"/api/v1/copies/{n}/verify").json()
            check(f"A7-#{n} 自检主备 CRC 全过且数组一致",
                  v["overall_valid"] and v["primary"]["valid"] and v["backup"]["valid"]
                  and v["arrays_identical"],
                  f"primary_crc_ok={v['primary']['header']['header_crc_ok']}")

            # 按绝对偏移读取磁盘 GUID（主头 LBA1 + 头内偏移 56 = 568）
            rg = get_range(cli, n, gpt_disk_guid_offset(), 16)
            decoded = str(gpt_bytes_to_uuid(rg.content)).upper() if rg.status_code == 200 else None
            check(f"A8-#{n} 分段读取磁盘 GUID@568 与元数据一致（编号核对）",
                  rg.status_code == 200 and decoded == c["disk_guid"].upper(),
                  f"读到 {decoded} / 元数据 {c['disk_guid']}")
            check(f"A8b-#{n} range 响应头带 Content-Range/X-SHA256",
                  rg.headers.get("content-range", "").startswith("bytes 568-583/")
                  and rg.headers.get("x-sha256") == sha(rg.content),
                  rg.headers.get("content-range", ""))

            for p in c["partitions"]:
                rp = get_range(cli, n, p["unique_guid_offset"], 16)
                pu = str(gpt_bytes_to_uuid(rp.content)).upper() if rp.status_code == 200 else None
                check(f"A9-#{n} slot{p['slot']} 分段读取 PARTUUID@{p['unique_guid_offset']} 与元数据一致",
                      rp.status_code == 200 and pu == p["unique_guid"].upper(),
                      f"{p['name']}: {pu}")
                rt = get_range(cli, n, p["type_guid_offset"], 16)
                tu = str(gpt_bytes_to_uuid(rt.content)).upper() if rt.status_code == 200 else None
                check(f"A9b-#{n} slot{p['slot']} 类型 GUID 保留",
                      rt.status_code == 200 and tu == p["type_guid"].upper(), tu or "")

                # 分区首扇区内容：HTTP 分段读取 == 本地母盘同区间
                head = get_range(cli, n, p["payload_offset"], 512)
                expect = local_master[p["payload_offset"] : p["payload_offset"] + 512]
                check(f"A10-#{n} {p['name']} 首扇区内容与母盘逐字节一致",
                      head.status_code == 200 and head.content == expect
                      and head.content.startswith(b"GPT-DR-SAMPLE"),
                      head.content[:24].decode("utf-8", "replace").replace("\n", " | "))

                # 分区中部一个 1024B 区间也一致
                mid_off = p["payload_offset"] + 4096 + 256
                mid = get_range(cli, n, mid_off, 1024)
                expect_mid = local_master[mid_off : mid_off + 1024]
                check(f"A11-#{n} {p['name']} 中部区间@{mid_off} 与母盘一致",
                      mid.status_code == 200 and mid.content == expect_mid)

        # 两份副本的分区内容区间必须彼此相同；GPT GUID 区间必须不同
        p0 = c1["partitions"][0]
        a = get_range(cli, 1, p0["payload_offset"], 4096).content
        b = get_range(cli, 2, p0["payload_offset"], 4096).content
        check("A12 两份副本同一分区内容分段读取一致", a == b)
        g1 = get_range(cli, 1, p0["unique_guid_offset"], 16).content
        g2 = get_range(cli, 2, p0["unique_guid_offset"], 16).content
        check("A13 两份副本同一槽位 PARTUUID 分段读取互不相同", g1 != g2)
        d1 = get_range(cli, 1, 568, 16).content
        d2 = get_range(cli, 2, 568, 16).content
        check("A14 两份副本磁盘 GUID 分段读取互不相同", d1 != d2)

        # 整盘下载 + 重叠一致性
        for c in copies:
            n = c["copy_no"]
            dl = cli.get(f"/api/v1/copies/{n}/download")
            check(f"A15-#{n} 整盘下载 200 且长度=镜像大小",
                  dl.status_code == 200 and len(dl.content) == c["size_bytes"],
                  f"{len(dl.content)} vs {c['size_bytes']}")
            check(f"A16-#{n} 整盘 SHA256 与注册表一致", sha(dl.content) == c["sha256"],
                  sha(dl.content)[:16])
            store_file = main_store / c["filename"]
            if store_file.exists():
                check(f"A17-#{n} 下载字节与落盘文件一致", dl.content == store_file.read_bytes())

            for off, length in [(0, 512), (568, 16), (1040, 16), (2048 * 512 + 777, 2048),
                                (c["partitions"][2]["payload_offset"] + 12345, 333)]:
                seg = get_range(cli, n, off, length)
                check(f"A18-#{n} 重叠一致 range[{off},{off+length}) == 下载切片",
                      seg.status_code == 200
                      and dl.content[off : off + length] == seg.content)

            # 下载端点原生 Range（206）与分段端点一致
            rr = cli.get(f"/api/v1/copies/{n}/download",
                         headers={"Range": "bytes=2048-4095"})
            seg = get_range(cli, n, 2048, 2048)
            check(f"A19-#{n} 下载 Range 请求返回 206 且与 /range 同区间一致",
                  rr.status_code == 206
                  and rr.headers.get("content-range") == f"bytes 2048-4095/{c['size_bytes']}"
                  and rr.content == seg.content,
                  rr.headers.get("content-range", ""))


def scenario_bad_primary(base: str, bad_master: Path) -> None:
    print("\n=== 场景 B：坏主表（主头 CRC 失败）-> 以备份表重建两份副本 ===")
    with httpx.Client(base_url=base, timeout=60.0) as cli:
        wait_healthy(base)
        m = cli.get("/api/v1/master").json()
        mp = m["master"]["primary"]
        mb = m["master"]["backup"]
        check("B1 主表判定无效且原因为 HEADER_CRC_MISMATCH",
              mp["valid"] is False and mp["code"] == "HEADER_CRC_MISMATCH",
              mp.get("reason", ""))
        check("B2 备份表有效", mb["valid"] is True)
        check("B3 裁决为 generate / backup-only（用备份重建）",
              m["adjudication"]["decision"] == "generate"
              and m["adjudication"]["mode"] == "backup-only"
              and m["adjudication"]["source_table"] == "backup",
              m["adjudication"]["message"][:100])

        r = cli.post("/api/v1/copies", json={"count": 2})
        check("B4 坏主表情况下仍成功生成两份副本", r.status_code == 201, f"HTTP {r.status_code} {r.text[:200]}")
        if r.status_code != 201:
            return
        copies = r.json()["copies"]
        check("B5 副本编号 1、2 且来源标记为 backup",
              [c["copy_no"] for c in copies] == [1, 2]
              and all(c["source_table"] == "backup" for c in copies))

        local_bad = bad_master.read_bytes()
        for c in copies:
            n = c["copy_no"]
            v = cli.get(f"/api/v1/copies/{n}/verify").json()
            check(f"B6-#{n} 重建副本主备均有效、CRC 通过、数组一致",
                  v["overall_valid"] and v["primary"]["valid"] and v["backup"]["valid"]
                  and v["arrays_identical"], str(v.get("consistency_problems")))
            rg = get_range(cli, n, 568, 16)
            check(f"B7-#{n} 新磁盘 GUID 分段读取与元数据一致",
                  rg.status_code == 200 and str(gpt_bytes_to_uuid(rg.content)).upper() == c["disk_guid"].upper())
            for p in c["partitions"]:
                rp = get_range(cli, n, p["unique_guid_offset"], 16)
                check(f"B8-#{n} {p['name']} PARTUUID 已换新且可按偏移读出",
                      rp.status_code == 200
                      and str(gpt_bytes_to_uuid(rp.content)).upper() == p["unique_guid"].upper())
                head = get_range(cli, n, p["payload_offset"], 512)
                expect = local_bad[p["payload_offset"] : p["payload_offset"] + 512]
                check(f"B9-#{n} {p['name']} 分区内容在主表损坏后仍完整保留",
                      head.content == expect and head.content.startswith(b"GPT-DR-SAMPLE"))
            dl = cli.get(f"/api/v1/copies/{n}/download")
            seg = get_range(cli, n, c["partitions"][0]["payload_offset"] + 100, 2000)
            check(f"B10-#{n} 重叠字节一致（range vs download）",
                  dl.status_code == 200
                  and dl.content[c["partitions"][0]["payload_offset"] + 100 :
                                c["partitions"][0]["payload_offset"] + 2100] == seg.content)


def scenario_both_bad(base: str) -> None:
    print("\n=== 场景 C：主备两份都坏 -> 拒绝生成并说明原因 ===")
    with httpx.Client(base_url=base, timeout=30.0) as cli:
        wait_healthy(base)
        m = cli.get("/api/v1/master").json()
        check("C1 体检显示主备均无效",
              m["master"]["primary"]["valid"] is False
              and m["master"]["backup"]["valid"] is False)
        check("C2 裁决为 refuse / BOTH_TABLES_BAD",
              m["adjudication"]["decision"] == "refuse"
              and m["adjudication"]["code"] == "BOTH_TABLES_BAD",
              m["adjudication"].get("message", "")[:120])
        check("C3 同时给出主表与备份表的具体原因",
              bool(m["adjudication"].get("primary_reason"))
              and bool(m["adjudication"].get("backup_reason")),
              f"P: {m['adjudication'].get('primary_reason','')[:60]} | B: {m['adjudication'].get('backup_reason','')[:60]}")
        r = cli.post("/api/v1/copies", json={"count": 1})
        check("C4 POST 被拒绝 HTTP 409 且 code=BOTH_TABLES_BAD",
              r.status_code == 409 and r.json()["detail"]["code"] == "BOTH_TABLES_BAD",
              f"HTTP {r.status_code}")
        check("C5 拒绝后副本列表为空", cli.get("/api/v1/copies").json()["count"] == 0)


def scenario_inconsistent(base: str) -> None:
    print("\n=== 场景 D：主备都有效但不一致 -> 拒绝生成并定位差异 ===")
    with httpx.Client(base_url=base, timeout=30.0) as cli:
        wait_healthy(base)
        m = cli.get("/api/v1/master").json()
        check("D1 两份表各自 CRC 有效",
              m["master"]["primary"]["valid"] is True
              and m["master"]["backup"]["valid"] is True)
        adj = m["adjudication"]
        check("D2 裁决为 refuse / TABLES_INCONSISTENT",
              adj["decision"] == "refuse" and adj["code"] == "TABLES_INCONSISTENT",
              adj.get("message", "")[:160])
        check("D3 原因定位到 UniquePartitionGUID 字段差异",
              "UniquePartitionGUID" in adj.get("message", ""), adj.get("message", "")[:200])
        r = cli.post("/api/v1/copies", json={"count": 1})
        check("D4 POST 被拒绝 HTTP 409 且 code=TABLES_INCONSISTENT",
              r.status_code == 409 and r.json()["detail"]["code"] == "TABLES_INCONSISTENT",
              f"HTTP {r.status_code}")
        check("D5 拒绝后副本列表为空", cli.get("/api/v1/copies").json()["count"] == 0)


def gpt_disk_guid_offset() -> int:
    # 与 app.gpt.PRIMARY_DISK_GUID_BYTE_OFFSET 保持同一常量语义
    return 1 * 512 + 56


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--main-url", default="http://127.0.0.1:18080")
    ap.add_argument("--bad-url", default="http://127.0.0.1:18081")
    ap.add_argument("--bothbad-url", default="http://127.0.0.1:18082")
    ap.add_argument("--inconsistent-url", default="http://127.0.0.1:18083")
    ap.add_argument("--workdir", default="/tmp/gpt-dr-live")
    ap.add_argument("--good-master", default="/workspace/data/sample-master.raw")
    ap.add_argument("--bad-master", default="/tmp/gpt-dr-live/fixtures/bad-primary-header.raw")
    args = ap.parse_args()

    work = Path(args.workdir)
    try:
        scenario_good_main(args.main_url, Path(args.good_master), work / "store-main")
        scenario_bad_primary(args.bad_url, Path(args.bad_master))
        scenario_both_bad(args.bothbad_url)
        scenario_inconsistent(args.inconsistent_url)
    except Exception as exc:  # noqa: BLE001
        print(f"\n[FATAL] 实测脚本异常：{type(exc).__name__}: {exc}")
        return 2

    total = len(CHECKS)
    failed = [c for c in CHECKS if not c[1]]
    print("\n================ 实测汇总 ================")
    print(f"检查项 {total} 个：通过 {total - len(failed)}，失败 {len(failed)}")
    if failed:
        print("失败项：")
        for name, _, detail in failed:
            print(f"  - {name} ({detail})")
        return 1
    print("全部通过 ✅")
    (work / "e2e-result.txt").write_text(
        f"checks={total} passed={total-len(failed)} failed={len(failed)}\n", encoding="utf-8"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
