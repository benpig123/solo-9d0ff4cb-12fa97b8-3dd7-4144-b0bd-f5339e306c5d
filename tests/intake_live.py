#!/usr/bin/env python3
"""验收入库真实 HTTP 实测驱动（由 scripts/run_intake_check.sh 启动服务后调用）。

四大试跑场景，对应题目点名的三项试跑：

  场景 1（demo 服务 18090）：把随仓 32MiB 样盘以“整份投递 + 原子改名”放入收件目录，
      按收件文件名 POST /api/v1/intake/{name} 验收入库 -> 201；核对原磁盘 GUID 与
      三个原 PARTUUID（HTTP 分段读字节解码）、/verify、整盘 SHA256；随后删除收件
      来件，再次整盘下载必须与入库字节完全一致；并验证 JSON body 入口。

  场景 2（demo 服务 18090，同名换件）：准备两块 64MiB、GUID 完全不同的合法 GPT
      镜像 A/B；后台线程持续用 os.link + os.replace 原子替换 inbox/swap-race.raw
      的同名文件，同时发起一次验收入库。断言入库结果恰好是 A/B 中**某一份完整
      镜像**（SHA256 与 GUID 完全对上），绝不出现半新半旧拼接——证明核验与入库
      用的是同一个被钉住的 inode 镜像。再做一次“请求前就把同名文件从 C 原子换成
      D”的确定性对照，断言入库的是 D。

  场景 3a（collide 服务 18091，cap=100）：8 个并发请求验收同一个 collide.raw ->
      恰好 1 个 201（副本 #1），其余 7 个 409 GUID_CONFLICT，冲突明细都带同一冲突
      标识与 existing_copy_no=1。

  场景 3b（cap 服务 18092，MAX_TOTAL_COPIES=5）：先顺序验收 1 份种子（#1），
      再并发发起 3 个验收（不同镜像）+ 3 个生成（POST /copies）；共用上限 5 ->
      恰好再成功 4 个、2 个 400 TOO_MANY_COPIES，最终副本号恰为 1..5、连续无重号。

输出与 tests/e2e_http.py 同样的 PASS/FAIL 清单，末尾汇总并以退出码表示成败。
"""

from __future__ import annotations

import argparse
import hashlib
import os
import shutil
import sys
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import httpx

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

from app import gpt  # noqa: E402
from app import copies as copies_mod  # noqa: E402
from app.sample import (  # noqa: E402
    build_sample_master,
    sample_disk_guid,
    sample_partition_unique_guid,
    SAMPLE_PARTITIONS,
)

CHECKS: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> bool:
    CHECKS.append((name, bool(ok), detail))
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail else ""), flush=True)
    return bool(ok)


def sha256_file(p: Path) -> str:
    h = hashlib.sha256()
    with open(p, "rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def uuid_from_bytes(raw: bytes) -> str:
    return str(uuid.UUID(bytes_le=raw)).upper()


def wait_healthy(base: str, timeout: float = 60.0) -> None:
    deadline = time.time() + timeout
    last = ""
    while time.time() < deadline:
        try:
            r = httpx.get(f"{base}/healthz", timeout=3)
            if r.status_code == 200:
                print(f"  服务就绪：{base} copy_count={r.json().get('copy_count')}", flush=True)
                return
            last = f"HTTP {r.status_code}"
        except Exception as exc:  # noqa: BLE001
            last = f"{type(exc).__name__}: {exc}"
        time.sleep(0.5)
    raise RuntimeError(f"服务未就绪 {base}: {last}")


def atomic_deliver(src: Path, inbox: Path, name: str) -> Path:
    """模拟整份投递：复制到同目录临时文件后 os.replace 原子改名。"""
    inbox.mkdir(parents=True, exist_ok=True)
    tmp = inbox / f".delivery-{uuid.uuid4().hex[:8]}.tmp"
    shutil.copyfile(src, tmp)
    dst = inbox / name
    os.replace(tmp, dst)
    return dst


def make_rotated_variant(
    base_image: bytes,
    out_path: Path,
    *,
    disk_guid: str,
    part_guids: list[str],
    label: str,
) -> dict:
    """以一份合法样盘字节为底，生成 GUID 全部固定的新合法 GPT 镜像（分区内容保留）。

    这里的“新 GUID”对该变体自身而言就是它作为异地来件时的**原始**磁盘/PARTUUID，
    验收必须原样保留。
    """
    out_path.parent.mkdir(parents=True, exist_ok=True)
    inspection = gpt.inspect_disk_bytes(base_image)
    assert inspection.layout is not None and inspection.primary.valid and inspection.backup.valid
    decision = gpt.adjudicate(inspection)
    part_iter = iter([uuid.UUID(g) for g in part_guids])
    plan = copies_mod.plan_copy(
        inspection,
        decision,
        0,
        disk_guid=uuid.UUID(disk_guid),
        guid_factory=lambda: next(part_iter),
    )
    regions = copies_mod.build_regions(plan, inspection.layout)
    image = bytearray(base_image)
    gpt.apply_gpt_regions(image, inspection.layout, **regions)
    out_path.write_bytes(bytes(image))
    insp2 = gpt.inspect_path(out_path)
    return {
        "label": label,
        "path": out_path,
        "sha256": hashlib.sha256(bytes(image)).hexdigest(),
        "disk_guid": str(insp2.primary.header.disk_guid).upper(),  # type: ignore[union-attr]
        "part_guids": [str(e.unique_guid).upper() for e in insp2.primary.entries],
        "size_bytes": len(image),
    }


def make_minimal_disk(path: Path, *, disk_guid: str, part_guid: str, name: str) -> dict:
    """轻量合法 GPT 盘（1MiB，1 分区），用于并发批次。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    size = 1024 * 1024
    layout = gpt.DiskLayout(size)
    image = bytearray(size)
    entry = gpt.PartitionEntry(
        type_guid=uuid.UUID(gpt.GUID_LINUX_FS),
        unique_guid=uuid.UUID(part_guid),
        start_lba=100,
        end_lba=200,
        attributes=0,
        name=name,
        slot=0,
    )
    marker = b"INTAKE-LIVE-CONCURRENCY-MARKER\n"
    image[entry.start_byte : entry.start_byte + len(marker)] = marker
    slots: list[gpt.PartitionEntry | None] = [None] * 128
    slots[0] = entry
    array = gpt.build_entry_array(slots)
    crc = gpt.crc32_ieee(array)
    gpt.apply_gpt_regions(
        image,
        layout,
        mbr=gpt.build_protective_mbr(layout.total_sectors),
        primary_header=gpt.build_header_sector("primary", layout, uuid.UUID(disk_guid), crc),
        entry_array=array,
        backup_header=gpt.build_header_sector("backup", layout, uuid.UUID(disk_guid), crc),
    )
    path.write_bytes(bytes(image))
    return {"disk_guid": disk_guid.upper(), "part_guid": part_guid.upper(),
            "sha256": hashlib.sha256(bytes(image)).hexdigest()}


def staging_leftover(store: Path) -> list[str]:
    d = store / ".staging"
    return [p.name for p in d.iterdir()] if d.is_dir() else []


# ---------------------------------------------------------------------------
# 场景 1：样盘验收入库 + 原 PARTUUID 核对 + 删来件读回
# ---------------------------------------------------------------------------

def scenario_sample_intake(base: str, work: Path, sample_master: Path) -> None:
    print("\n=== 场景 1：样盘按收件文件名验收入库（保留原 PARTUUID）===", flush=True)
    inbox = work / "demo" / "inbox"
    store = work / "demo" / "copies"
    inbox.mkdir(parents=True, exist_ok=True)
    wait_healthy(base)
    with httpx.Client(base_url=base, timeout=120.0) as cli:
        h = cli.get("/healthz").json()
        check("1-0 healthz 正常且收件库同文件系统、上限 100",
              h["status"] == "ok" and h["inbox_and_store_same_filesystem"] is True
              and h["max_total_copies"] == 100,
              f"inbox={h['inbox_dir']} same_fs={h['inbox_and_store_same_filesystem']}")

        name = "offsite-dr-sample.raw"
        delivered = atomic_deliver(sample_master, inbox, name)
        src_sha = sha256_file(delivered)
        check("1-1 样盘已整份投递到收件目录（原子改名）", delivered.is_file(),
              f"{delivered} {delivered.stat().st_size}B sha={src_sha[:16]}")

        lb = cli.get("/api/v1/inbox").json()
        check("1-2 GET /api/v1/inbox 列出收件文件且声明同文件系统",
              lb["count"] >= 1 and any(f["filename"] == name for f in lb["files"])
              and lb["inbox_and_store_same_filesystem"] is True,
              f"files={[f['filename'] for f in lb['files']]}")

        r = cli.post(f"/api/v1/intake/{name}")
        check("1-3 POST /api/v1/intake/{filename} -> 201", r.status_code == 201, f"HTTP {r.status_code} {r.text[:200]}")
        if r.status_code != 201:
            return
        d = r.json()
        n = d["copy_no"]
        check("1-4 入库副本号=1 且 origin=intake、记录收件文件名",
              n == 1 and d["origin"] == "intake" and d["inbox_name"] == name
              and d["filename"] == "copy-0001.raw", f"copy_no={n}")

        expect_disk = str(sample_disk_guid()).upper()
        check("1-5 原样保留样盘原磁盘 GUID（未轮换）", d["disk_guid"] == expect_disk,
              f"got={d['disk_guid']} expect={expect_disk}")
        expect_parts = [
            (spec.slot, str(sample_partition_unique_guid(spec)).upper(), spec.name)
            for spec in SAMPLE_PARTITIONS
        ]
        got_parts = [(p["slot"], p["unique_guid"], p["name"]) for p in d["copy"]["partitions"]]
        check("1-6 三个分区原 PARTUUID/名称/槽位全部原样保留", got_parts == expect_parts,
              ",".join(g for _, g, _ in got_parts))
        rep = d["intake"]
        check("1-7 验收报告：主备均有效、数组一致、保留 GUID 模式、校验 4 个 GUID",
              rep["gpt"]["primary_valid"] and rep["gpt"]["backup_valid"]
              and rep["gpt"]["arrays_identical"]
              and rep["gpt"]["mode"] == "both-consistent-preserve-guid"
              and rep["guids_checked"] == 4 and rep["conflict_count"] == 0,
              rep["gpt"]["mode"])
        check("1-8 入库 SHA256 与来件一致（同一份字节）", d["sha256"] == src_sha,
              f"{d['sha256'][:16]} vs {src_sha[:16]}")

        rg = cli.get(f"/api/v1/copies/{n}/range",
                     params={"offset": gpt.PRIMARY_DISK_GUID_BYTE_OFFSET, "length": 16})
        decoded_disk = uuid_from_bytes(rg.content) if rg.status_code == 200 else None
        check("1-9 /range@568 读出的磁盘 GUID 解码后等于原磁盘 GUID",
              rg.status_code == 200 and decoded_disk == expect_disk,
              f"decoded={decoded_disk}")
        part_ok = True
        detail = []
        for p in d["copy"]["partitions"]:
            rr = cli.get(f"/api/v1/copies/{n}/range",
                         params={"offset": p["unique_guid_offset"], "length": 16})
            dec = uuid_from_bytes(rr.content) if rr.status_code == 200 else None
            ok = rr.status_code == 200 and dec == p["unique_guid"].upper()
            part_ok = part_ok and ok
            detail.append(f"slot{p['slot']}={dec}")
        check("1-10 三个分区 PARTUUID 偏移分段读取逐一核对通过（可沿用原 PARTUUID 挂载）",
              part_ok, " ; ".join(detail))

        v = cli.get(f"/api/v1/copies/{n}/verify").json()
        check("1-11 入库副本 /verify 主备 CRC 全过且一致",
              v["overall_valid"] and v["arrays_identical"], f"overall={v['overall_valid']}")

        dl = cli.get(f"/api/v1/copies/{n}/download")
        dl_sha = hashlib.sha256(dl.content).hexdigest()
        check("1-12 整盘下载 200、长度 32MiB、SHA256 与入库来件完全一致",
              dl.status_code == 200 and len(dl.content) == 32 * 1024 * 1024 and dl_sha == src_sha,
              f"len={len(dl.content)} sha={dl_sha[:16]}")

        (inbox / name).unlink()
        lb2 = cli.get("/api/v1/inbox").json()
        check("1-13 收件来件删除后收件目录为空", lb2["count"] == 0, f"count={lb2['count']}")
        dl2 = cli.get(f"/api/v1/copies/{n}/download")
        dl2_sha = hashlib.sha256(dl2.content).hexdigest()
        check("1-14 来件被删除后仍能按副本号读回入库时全部原始字节",
              dl2.status_code == 200 and dl2_sha == src_sha, f"sha={dl2_sha[:16]}")
        check("1-15 库内正式文件 copy-0001.raw 存在且哈希一致",
              (store / "copy-0001.raw").is_file()
              and sha256_file(store / "copy-0001.raw") == src_sha)

        jdisk = make_minimal_disk(
            inbox / "json-demo.raw",
            disk_guid="d0d0d0d0-0000-4000-8000-0000000000d0",
            part_guid="d1d1d1d1-0000-4000-8000-0000000000d1",
            name="JSON入口演示盘",
        )
        rj = cli.post("/api/v1/intake", json={"filename": "json-demo.raw", "note": "live json"})
        check("1-16 JSON body 入口 POST /api/v1/intake -> 201 副本 #2 且 GUID 保留",
              rj.status_code == 201 and rj.json().get("copy_no") == 2
              and rj.json().get("disk_guid") == jdisk["disk_guid"], rj.text[:160])


# ---------------------------------------------------------------------------
# 场景 2：同名文件中途换件 —— 钉住同一镜像
# ---------------------------------------------------------------------------

def scenario_same_name_swap(base: str, work: Path, sample_master: Path) -> None:
    print("\n=== 场景 2：同名文件中途原子换件，核验与入库必须是同一份镜像 ===", flush=True)
    inbox = work / "demo" / "inbox"
    swapdir = work / "swap"
    swapdir.mkdir(parents=True, exist_ok=True)
    inbox.mkdir(parents=True, exist_ok=True)
    wait_healthy(base)

    base64 = swapdir / "base64.raw"
    if not base64.exists():
        build_sample_master(base64, size_mib=64)
    base_bytes = base64.read_bytes()
    variant_a = make_rotated_variant(
        base_bytes, swapdir / "race-A.raw",
        disk_guid="a1a1a1a1-0001-4000-8000-00000000000a",
        part_guids=["a2a2a2a2-0002-4000-8000-00000000000a",
                    "a3a3a3a3-0003-4000-8000-00000000000a",
                    "a4a4a4a4-0004-4000-8000-00000000000a"],
        label="A",
    )
    variant_b = make_rotated_variant(
        base_bytes, swapdir / "race-B.raw",
        disk_guid="b1b1b1b1-0001-4000-8000-00000000000b",
        part_guids=["b2b2b2b2-0002-4000-8000-00000000000b",
                    "b3b3b3b3-0003-4000-8000-00000000000b",
                    "b4b4b4b4-0004-4000-8000-00000000000b"],
        label="B",
    )
    check("2-0 两块 64MiB 换件镜像各自主备有效且 GUID 不同",
          variant_a["disk_guid"] != variant_b["disk_guid"]
          and len(variant_a["part_guids"]) == 3,
          f"A={variant_a['disk_guid']} B={variant_b['disk_guid']} size={variant_a['size_bytes']}")

    race_name = "swap-race.raw"
    race_path = inbox / race_name
    link_path = inbox / ".swap-link"
    stop = threading.Event()
    state = {"replacements": 0, "errors": 0}

    def swapper() -> None:
        i = 0
        while not stop.is_set():
            src = variant_a["path"] if i % 2 == 0 else variant_b["path"]
            try:
                try:
                    link_path.unlink()
                except FileNotFoundError:
                    pass
                os.link(src, link_path)
                os.replace(link_path, race_path)
                state["replacements"] += 1
            except OSError:
                state["errors"] += 1
            i += 1

    os.link(variant_a["path"], link_path)
    os.replace(link_path, race_path)
    th = threading.Thread(target=swapper, name="same-name-swapper", daemon=True)
    th.start()
    time.sleep(0.1)

    t0 = time.time()
    try:
        with httpx.Client(base_url=base, timeout=300.0) as cli:
            r = cli.post(f"/api/v1/intake/{race_name}")
    finally:
        stop.set()
        th.join(timeout=10)
    dt = time.time() - t0
    time.sleep(0.05)
    print(f"  换件线程在验收请求期间完成原子替换 {state['replacements']} 次（错误 {state['errors']}），"
          f"请求耗时 {dt:.2f}s", flush=True)

    check("2-1 换件风暴中验收入库仍返回 201（钉住的是某一份完整镜像）",
          r.status_code == 201, f"HTTP {r.status_code} {r.text[:200]}")
    if r.status_code == 201:
        d = r.json()
        n = d["copy_no"]
        with httpx.Client(base_url=base, timeout=300.0) as cli:
            dl = cli.get(f"/api/v1/copies/{n}/download")
            meta = cli.get(f"/api/v1/copies/{n}").json()
            ver = cli.get(f"/api/v1/copies/{n}/verify").json()
        dl_sha = hashlib.sha256(dl.content).hexdigest()
        winner = variant_a if dl_sha == variant_a["sha256"] else variant_b if dl_sha == variant_b["sha256"] else None
        check("2-2 入库整盘字节恰好等于 A 或 B 中的一份完整镜像（无拼接/无损坏）",
              winner is not None and dl.status_code == 200 and len(dl.content) == 64 * 1024 * 1024,
              f"winner={winner['label'] if winner else 'NONE'} dl_sha={dl_sha[:16]} "
              f"A={variant_a['sha256'][:16]} B={variant_b['sha256'][:16]}")
        check("2-3 元数据磁盘 GUID 与胜出镜像一致，且等于验收报告 SHA 对应的同一份",
              winner is not None and meta["disk_guid"] == winner["disk_guid"]
              and d["intake"]["sha256"] == winner["sha256"]
              and d["disk_guid"] == winner["disk_guid"],
              f"meta={meta['disk_guid']} winner={winner['disk_guid'] if winner else '-'}")
        check("2-4 入库副本主备 GPT 自检通过（核验的就是入库字节）",
              ver["overall_valid"] and ver["arrays_identical"], f"overall={ver['overall_valid']}")
        check("2-5 换件确实发生过（>10 次原子替换），场景具备中段换件压力",
              state["replacements"] > 10 and state["errors"] == 0,
              f"replacements={state['replacements']}")

    var_c = make_rotated_variant(
        base_bytes, swapdir / "swap-C.raw",
        disk_guid="c1c1c1c1-0001-4000-8000-00000000000c",
        part_guids=["c2c2c2c2-0002-4000-8000-00000000000c",
                    "c3c3c3c3-0003-4000-8000-00000000000c",
                    "c4c4c4c4-0004-4000-8000-00000000000c"], label="C")
    var_d = make_rotated_variant(
        base_bytes, swapdir / "swap-D.raw",
        disk_guid="d1d1d1d1-0001-4000-8000-00000000000d",
        part_guids=["d2d2d2d2-0002-4000-8000-00000000000d",
                    "d3d3d3d3-0003-4000-8000-00000000000d",
                    "d4d4d4d4-0004-4000-8000-00000000000d"], label="D")
    fixed_name = "swap-fixed.raw"
    fixed_path = inbox / fixed_name
    fixed_path.write_bytes(var_c["path"].read_bytes())
    replace_tmp = inbox / ".swap-d.tmp"
    shutil.copyfile(var_d["path"], replace_tmp)
    os.replace(replace_tmp, fixed_path)
    with httpx.Client(base_url=base, timeout=300.0) as cli:
        r = cli.post(f"/api/v1/intake/{fixed_name}")
    check("2-6 请求前同名换件 C->D：验收 201 且入库的是当前命名内容 D",
          r.status_code == 201 and r.json()["disk_guid"] == var_d["disk_guid"]
          and r.json()["sha256"] == var_d["sha256"],
          f"HTTP {r.status_code} got={r.json().get('disk_guid') if r.status_code == 201 else r.text[:120]}")


# ---------------------------------------------------------------------------
# 场景 3a：并发撞号
# ---------------------------------------------------------------------------

def scenario_collision(base: str, work: Path, sample_master: Path) -> None:
    print("\n=== 场景 3a：8 个并发验收同一来件 -> 恰好 1 个入库，其余报冲突标识+副本号 ===", flush=True)
    inbox = work / "collide" / "inbox"
    store = work / "collide" / "copies"
    inbox.mkdir(parents=True, exist_ok=True)
    wait_healthy(base)

    with httpx.Client(base_url=base, timeout=120.0) as cli:
        h = cli.get("/healthz").json()
        check("3a-0 撞号服务上限=100 且初始副本数=0",
              h["max_total_copies"] == 100 and h["copy_count"] == 0,
              f"cap={h['max_total_copies']} count={h['copy_count']}")

    collide = make_rotated_variant(
        sample_master.read_bytes(), inbox / "collide.raw",
        disk_guid="c011de00-0000-4000-8000-000000000001",
        part_guids=["c011de00-0001-4000-8000-000000000001",
                    "c011de00-0002-4000-8000-000000000001",
                    "c011de00-0003-4000-8000-000000000001"],
        label="collide",
    )

    def post_collide(_idx: int) -> tuple[int, dict]:
        try:
            r = httpx.post(f"{base}/api/v1/intake/collide.raw", timeout=300)
            return r.status_code, r.json()
        except Exception as exc:  # noqa: BLE001
            return 0, {"_exc": f"{type(exc).__name__}: {exc}"}

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(post_collide, range(8)))

    wins = [(s, j) for s, j in results if s == 201]
    conflicts = [(s, j) for s, j in results if s == 409]
    other = [(s, j) for s, j in results if s not in (201, 409)]
    check("3a-1 8 个并发同名验收恰好 1 个 201", len(wins) == 1,
          f"201={len(wins)} 409={len(conflicts)} other={len(other)} "
          f"{[(s, j.get('detail', {}).get('code')) for s, j in other]}")
    check("3a-2 其余 7 个全部 409 GUID_CONFLICT",
          len(conflicts) == 7 and all(j.get("detail", {}).get("code") == "GUID_CONFLICT" for _, j in conflicts),
          "codes=" + ",".join(str(j.get("detail", {}).get("code")) for _, j in conflicts))
    if wins:
        winner_no = wins[0][1]["copy_no"]
        winner_guid = wins[0][1]["disk_guid"]
        check("3a-3 胜出者副本号=1（提交点连续编号）且保留 collide 原磁盘 GUID",
              winner_no == 1 and winner_guid == collide["disk_guid"],
              f"winner_no={winner_no} guid={winner_guid}")
        good_report = True
        for _s, j in conflicts:
            detail = j.get("detail", {})
            cs = detail.get("conflicts", [])
            disk_hit = [c for c in cs if c["guid"] == collide["disk_guid"]]
            if not (detail.get("code") == "GUID_CONFLICT" and disk_hit
                    and disk_hit[0]["existing_copy_no"] == winner_no):
                good_report = False
        check("3a-4 每个冲突响应都报出冲突标识与副本号 #1", good_report,
              "all 7 conflicts reference guid + existing_copy_no=1")

    with httpx.Client(base_url=base, timeout=120.0) as cli:
        lst = cli.get("/api/v1/copies").json()
        check("3a-5 并发撞号后库中仍只有 1 份副本、无重号",
              lst["count"] == 1 and [c["copy_no"] for c in lst["copies"]] == [1],
              f"nos={[c['copy_no'] for c in lst['copies']]}")
        rr = cli.get("/api/v1/copies/1/range",
                     params={"offset": gpt.PRIMARY_DISK_GUID_BYTE_OFFSET, "length": 16})
        check("3a-6 胜出副本 #1 按号读磁盘 GUID@568 与原 GUID 一致",
              rr.status_code == 200 and uuid_from_bytes(rr.content) == collide["disk_guid"])

    copy_files = sorted(p.name for p in store.glob("copy-*.raw"))
    check("3a-7 正式文件仅 copy-0001.raw 且 .staging 无残留",
          copy_files == ["copy-0001.raw"] and not staging_leftover(store),
          f"files={copy_files} staging={staging_leftover(store)}")


# ---------------------------------------------------------------------------
# 场景 3b：验收 + 生成混合并发共用上限
# ---------------------------------------------------------------------------

def scenario_cap(base: str, work: Path) -> None:
    print("\n=== 场景 3b：验收/生成混合并发共用 MAX_TOTAL_COPIES=5（已有种子 #1）===", flush=True)
    inbox = work / "cap" / "inbox"
    store = work / "cap" / "copies"
    inbox.mkdir(parents=True, exist_ok=True)
    wait_healthy(base)

    with httpx.Client(base_url=base, timeout=120.0) as cli:
        h = cli.get("/healthz").json()
        check("3b-0 cap 服务上限=5 且初始副本数=0",
              h["max_total_copies"] == 5 and h["copy_count"] == 0,
              f"cap={h['max_total_copies']} count={h['copy_count']}")

    seed = make_minimal_disk(
        inbox / "seed.raw",
        disk_guid="5EED0001-0000-4000-8000-000000000001",
        part_guid="5EED0002-0000-4000-8000-000000000002",
        name="上限种子盘",
    )
    r = httpx.post(f"{base}/api/v1/intake/seed.raw", timeout=120)
    check("3b-1 种子验收 -> 201 副本 #1", r.status_code == 201 and r.json()["copy_no"] == 1
          and r.json()["disk_guid"] == seed["disk_guid"], f"HTTP {r.status_code}")

    burst_names = []
    for i in range(3):
        nm = f"burst-intake-{i}.raw"
        burst_names.append(nm)
        make_minimal_disk(
            inbox / nm,
            disk_guid=f"B000000{i}-0000-4000-8000-00000000000{i}",
            part_guid=f"B100000{i}-0000-4000-8000-00000000000{i}",
            name=f"并发上限验收盘{i}",
        )

    def post_intake(i: int) -> tuple[str, int, str]:
        r = httpx.post(f"{base}/api/v1/intake/{burst_names[i]}", timeout=300)
        try:
            code = r.json().get("detail", {}).get("code", "") if r.status_code >= 400 else "OK"
        except Exception:  # noqa: BLE001
            code = "BADJSON"
        return "intake", r.status_code, code

    def post_generate(_i: int) -> tuple[str, int, str]:
        r = httpx.post(f"{base}/api/v1/copies", json={"count": 1}, timeout=300)
        try:
            code = r.json().get("detail", {}).get("code", "") if r.status_code >= 400 else "OK"
        except Exception:  # noqa: BLE001
            code = "BADJSON"
        return "generate", r.status_code, code

    jobs = [("intake", i) for i in range(3)] + [("generate", i) for i in range(3)]
    with ThreadPoolExecutor(max_workers=6) as pool:
        futs = [pool.submit(post_intake if kind == "intake" else post_generate, i)
                for kind, i in jobs]
        burst = [f.result() for f in futs]

    successes = [b for b in burst if b[1] == 201]
    cap_rejects = [b for b in burst if b[1] == 400 and b[2] == "TOO_MANY_COPIES"]
    other_bad = [b for b in burst if b not in successes and b not in cap_rejects]
    check("3b-2 6 个混合并发请求中恰好 4 个成功（上限剩余名额 5-1）", len(successes) == 4,
          "results=" + ",".join(f"{k}:{s}/{c}" for k, s, c in burst))
    check("3b-3 其余 2 个均被共用上限拒绝 TOO_MANY_COPIES(400)",
          len(cap_rejects) == 2 and not other_bad,
          f"cap_rejects={len(cap_rejects)} other={other_bad}")
    origins = {}
    with httpx.Client(base_url=base, timeout=120.0) as cli:
        lst = cli.get("/api/v1/copies").json()
        nos = sorted(c["copy_no"] for c in lst["copies"])
        for c in lst["copies"]:
            origins[c.get("origin", "generated")] = origins.get(c.get("origin", "generated"), 0) + 1
        check("3b-4 最终副本总数=5 且副本号恰为 1..5（验收/生成共用上限、连续无重号）",
              lst["count"] == 5 and nos == [1, 2, 3, 4, 5], f"nos={nos} origins={origins}")
        guid_ok = True
        for c in lst["copies"]:
            rr = cli.get(f"/api/v1/copies/{c['copy_no']}/range",
                         params={"offset": gpt.PRIMARY_DISK_GUID_BYTE_OFFSET, "length": 16})
            if rr.status_code != 200 or uuid_from_bytes(rr.content) != c["disk_guid"]:
                guid_ok = False
        check("3b-5 1..5 全部副本按号读磁盘 GUID@568 与元数据一致", guid_ok)

    copy_files = sorted(p.name for p in store.glob("copy-*.raw"))
    check("3b-6 库内正式文件恰为 copy-0001..0005 且 .staging 无残留",
          copy_files == [f"copy-{i:04d}.raw" for i in range(1, 6)] and not staging_leftover(store),
          f"files={copy_files} staging={staging_leftover(store)}")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--demo-url", default="http://127.0.0.1:18090")
    ap.add_argument("--collide-url", default="http://127.0.0.1:18091")
    ap.add_argument("--cap-url", default="http://127.0.0.1:18092")
    ap.add_argument("--workdir", default="/tmp/gpt-intake-live")
    ap.add_argument("--sample-master", default=str(REPO_ROOT / "data" / "sample-master.raw"))
    args = ap.parse_args()

    work = Path(args.workdir)
    work.mkdir(parents=True, exist_ok=True)
    sample_master = Path(args.sample_master)
    if not sample_master.is_file():
        print(f"样盘不存在：{sample_master}", file=sys.stderr)
        return 2

    scenario_sample_intake(args.demo_url, work, sample_master)
    scenario_same_name_swap(args.demo_url, work, sample_master)
    scenario_collision(args.collide_url, work, sample_master)
    scenario_cap(args.cap_url, work)

    total = len(CHECKS)
    passed = sum(1 for _, ok, _ in CHECKS if ok)
    print("\n================ 验收入库实测汇总 ================", flush=True)
    print(f"检查项 {total} 个：通过 {passed}，失败 {total - passed}", flush=True)
    if passed == total:
        print("全部通过 ✅", flush=True)
        return 0
    print("存在失败项 ❌", flush=True)
    for name, ok, detail in CHECKS:
        if not ok:
            print(f"  FAILED: {name} — {detail}", flush=True)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
