"""验收入库（intake）专项测试。

覆盖题目对新 API 的全部硬性要求：

* 按收件文件名入库，原样保留来件磁盘 GUID 与原 PARTUUID（不轮换、不重建 GPT）；
* 主备 GPT 都校验通过且逐字节一致才入库；单表有效也拒绝（验收不做重建）；
* 磁盘 GUID / PARTUUID 与库中已有副本重复 -> 409，报出冲突标识与副本号；
* 验收与生成共用 ``MAX_TOTAL_COPIES``，多线程并发也不超限、不重号；
* 失败/中断/未提交镜像不产生正式副本，重启（新建 CopyStore）前后都查不到；
* 同名文件原子换件后，验收与入库使用同一份被钉住的镜像；
* 入库后来件被删除，仍可按副本号读回入库时的全部原始字节。
"""

from __future__ import annotations

import hashlib
import os
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import quote

import pytest
from fastapi.testclient import TestClient

from app import gpt, intake as intake_mod
from app.config import Settings
from app.main import create_app
from app.sample import (
    SAMPLE_PARTITIONS,
    build_sample_master,
    sample_disk_guid,
    sample_partition_unique_guid,
)
from app.store import CopyStore
from scripts.make_fixtures import create_fixtures


# ---------------------------------------------------------------------------
# 夹具与小工具
# ---------------------------------------------------------------------------

def make_settings(
    tmp_path: Path,
    *,
    max_total: int = 100,
    max_batch: int = 16,
    master: Path | None = None,
    inbox: Path | None = None,
    store: Path | None = None,
) -> tuple[Settings, Path, Path, Path]:
    master = master or (tmp_path / "sample-master.raw")
    if not master.exists():
        build_sample_master(master)
    inbox = inbox or (tmp_path / "inbox")
    inbox.mkdir(parents=True, exist_ok=True)
    store = store or (tmp_path / "copies")
    cfg = Settings(
        master_raw_path=master,
        master_explicit=True,
        copy_store_dir=store,
        max_range_bytes=64 * 1024 * 1024,
        max_batch=max_batch,
        max_total_copies=max_total,
        host="127.0.0.1",
        port=0,
        inbox_dir=inbox,
    )
    return cfg, inbox, store, master


def make_client(cfg: Settings) -> TestClient:
    app = create_app(cfg)
    client = TestClient(app)
    client.__enter__()
    return client


def build_minimal_disk(
    path: Path,
    *,
    disk_guid: uuid.UUID | str | None = None,
    part_guid: uuid.UUID | str | None = None,
    size_bytes: int = 1024 * 1024,
    name: str = "offsite-dr-disk",
    slot: int = 0,
) -> dict:
    """构造一块主备都有效且逐字节一致的最小 GPT RAW（默认 1MiB、1 个分区）。

    GUID 可显式指定，便于制造“磁盘 GUID / PARTUUID 撞库”场景；比 32MiB 样盘
    轻量，适合并发测试。
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    layout = gpt.DiskLayout(size_bytes)
    image = bytearray(size_bytes)
    disk_uuid = disk_guid if isinstance(disk_guid, uuid.UUID) else uuid.UUID(str(disk_guid)) if disk_guid else uuid.uuid4()
    part_uuid = part_guid if isinstance(part_guid, uuid.UUID) else uuid.UUID(str(part_guid)) if part_guid else uuid.uuid4()

    entry = gpt.PartitionEntry(
        type_guid=uuid.UUID(gpt.GUID_LINUX_FS),
        unique_guid=part_uuid,
        start_lba=100,
        end_lba=200,
        attributes=0,
        name=name,
        slot=slot,
    )
    marker = b"INTAKE-MINIMAL-DISK-MARKER\n"
    off = entry.start_byte
    image[off : off + len(marker)] = marker
    slots: list[gpt.PartitionEntry | None] = [None] * gpt.MAX_PARTITION_ENTRIES
    slots[slot] = entry
    array = gpt.build_entry_array(slots)
    array_crc = gpt.crc32_ieee(array)
    regions = {
        "mbr": gpt.build_protective_mbr(layout.total_sectors),
        "primary_header": gpt.build_header_sector("primary", layout, disk_uuid, array_crc),
        "entry_array": array,
        "backup_header": gpt.build_header_sector("backup", layout, disk_uuid, array_crc),
    }
    gpt.apply_gpt_regions(image, layout, **regions)
    data = bytes(image)
    path.write_bytes(data)
    return {
        "path": path,
        "disk_guid": str(disk_uuid).upper(),
        "part_guid": str(part_uuid).upper(),
        "sha256": hashlib.sha256(data).hexdigest(),
        "size_bytes": len(data),
    }


def deliver_atomic(inbox: Path, filename: str, data: bytes) -> Path:
    """模拟来件整份投递：先写同目录临时文件再 os.replace 原子改名。"""
    inbox.mkdir(parents=True, exist_ok=True)
    tmp = inbox / f".delivery-{uuid.uuid4().hex[:8]}.tmp"
    tmp.write_bytes(data)
    dst = inbox / filename
    os.replace(tmp, dst)
    return dst


@pytest.fixture()
def env(tmp_path):
    cfg, inbox, store, master = make_settings(tmp_path)
    client = make_client(cfg)
    yield client, cfg, inbox, store, master
    client.__exit__(None, None, None)


# ---------------------------------------------------------------------------
# 1. 正常验收入库：原 GUID / PARTUUID 保留，删除来件后仍可读回
# ---------------------------------------------------------------------------

def test_intake_sample_preserves_original_guids_and_readback(env):
    client, cfg, inbox, store, master = env
    source_bytes = master.read_bytes()
    source_sha = hashlib.sha256(source_bytes).hexdigest()
    deliver_atomic(inbox, "offsite-dr-20261206.raw", source_bytes)

    r = client.post("/api/v1/intake/offsite-dr-20261206.raw")
    assert r.status_code == 201, r.text
    d = r.json()

    # 顶层与记录字段
    assert d["accepted"] is True
    assert d["copy_no"] == 1
    assert d["origin"] == "intake"
    assert d["inbox_name"] == "offsite-dr-20261206.raw"
    assert d["filename"] == "copy-0001.raw"
    assert d["sha256"] == source_sha
    assert d["size_bytes"] == len(source_bytes)

    rec = d["copy"]
    assert rec["origin"] == "intake"
    assert rec["inbox_name"] == "offsite-dr-20261206.raw"
    # 关键：沿用样盘（来件）原来的磁盘 GUID，而不是生成流程的新 uuid4
    assert rec["disk_guid"] == str(sample_disk_guid()).upper()
    expect_parts = [
        (spec.slot, str(sample_partition_unique_guid(spec)).upper(), spec.name)
        for spec in SAMPLE_PARTITIONS
    ]
    got_parts = [(p["slot"], p["unique_guid"], p["name"]) for p in rec["partitions"]]
    assert got_parts == expect_parts

    # 验收报告：主备都有效、数组逐字节一致、模式为保留 GUID
    rep = d["intake"]
    assert rep["gpt"]["mode"] == "both-consistent-preserve-guid"
    assert rep["gpt"]["primary_valid"] is True
    assert rep["gpt"]["backup_valid"] is True
    assert rep["gpt"]["arrays_identical"] is True
    assert rep["conflict_count"] == 0
    assert rep["guids_checked"] == 4  # 1 磁盘 GUID + 3 PARTUUID
    assert rep["image_same_as_verified_staging"] is True

    # 副本详情 / 分区接口同样给出原 PARTUUID
    got = client.get("/api/v1/copies/1").json()
    assert got["disk_guid"] == rec["disk_guid"] and got["origin"] == "intake"
    parts = client.get("/api/v1/copies/1/partitions").json()
    assert [p["unique_guid"] for p in parts["partitions"]] == [g for _, g, _ in expect_parts]

    # 按绝对偏移分段读出的 16 字节解码后必须等于来件原 GUID（沿用原 PARTUUID 挂载）
    rg = client.get(
        "/api/v1/copies/1/range",
        params={"offset": gpt.PRIMARY_DISK_GUID_BYTE_OFFSET, "length": 16},
    )
    assert rg.status_code == 200
    assert str(gpt.gpt_guid_to_uuid(rg.content)).upper() == rec["disk_guid"]
    for p in rec["partitions"]:
        rr = client.get(
            "/api/v1/copies/1/range",
            params={"offset": p["unique_guid_offset"], "length": 16},
        )
        assert str(gpt.gpt_guid_to_uuid(rr.content)).upper() == p["unique_guid"]

    # 自检通过
    assert client.get("/api/v1/copies/1/verify").json()["overall_valid"] is True

    # 入库后来件被删除：库内副本仍可整盘下载，且字节就是入库时的全部原始字节
    (inbox / "offsite-dr-20261206.raw").unlink()
    assert client.get("/api/v1/inbox").json()["count"] == 0
    dl = client.get("/api/v1/copies/1/download")
    assert dl.status_code == 200
    assert hashlib.sha256(dl.content).hexdigest() == source_sha
    assert (store / "copy-0001.raw").read_bytes() == source_bytes


def test_intake_json_body_chinese_name_and_alias_routes(env):
    client, _, inbox, _, _ = env
    a = build_minimal_disk(inbox / "variant-a.raw", disk_guid="aaaaaaaa-1111-4111-8111-aaaaaaaaaaaa",
                           part_guid="bbbbbbbb-2222-4222-8222-bbbbbbbbbbbb", name="A盘")
    # JSON body 入口
    r = client.post("/api/v1/intake", json={"filename": "variant-a.raw", "note": "json 入口"})
    assert r.status_code == 201, r.text
    assert r.json()["copy_no"] == 1

    # 中文文件名路径式入口（百分号编码）
    cn_name = "异地灾备盘-2026-12-06.raw"
    build_minimal_disk(inbox / cn_name, disk_guid="cccccccc-3333-4333-8333-cccccccccccc",
                       part_guid="dddddddd-4444-4444-8444-dddddddddddd", name="异地")
    r = client.post("/api/v1/intake/" + quote(cn_name), params={"note": "中文名"})
    assert r.status_code == 201, r.text
    assert r.json()["copy_no"] == 2
    assert r.json()["inbox_name"] == cn_name

    # 别名入口 /api/v1/inbox/{filename}/accept
    build_minimal_disk(inbox / "alias-disk.raw", disk_guid="eeeeeeee-5555-4555-8555-eeeeeeeeeeee",
                       part_guid="ffffffff-6666-4666-8666-ffffffffffff")
    r = client.post("/api/v1/inbox/alias-disk.raw/accept")
    assert r.status_code == 201, r.text
    assert r.json()["copy_no"] == 3

    listing = client.get("/api/v1/inbox").json()
    assert listing["count"] == 3
    assert listing["inbox_and_store_same_filesystem"] is True
    names = {f["filename"] for f in listing["files"]}
    assert {"variant-a.raw", cn_name, "alias-disk.raw"} <= names


# ---------------------------------------------------------------------------
# 2. GUID / PARTUUID 撞库：报冲突标识与副本号，拒绝入库
# ---------------------------------------------------------------------------

def test_duplicate_disk_guid_conflict_reports_copy_no(env):
    client, _, inbox, store, _ = env
    g_disk = "12345678-1234-4234-8234-123456789abc"
    g_part = "87654321-4321-4321-8321-cba987654321"
    d1 = build_minimal_disk(inbox / "same-disk-a.raw", disk_guid=g_disk, part_guid=g_part)
    r = client.post("/api/v1/intake/same-disk-a.raw")
    assert r.status_code == 201, r.text
    assert r.json()["copy_no"] == 1

    # 同一份镜像换个收件名再来 -> 409，冲突里必须有磁盘 GUID 且副本号=1
    deliver_atomic(inbox, "same-disk-b.raw", Path(d1["path"]).read_bytes())
    r = client.post("/api/v1/intake/same-disk-b.raw")
    assert r.status_code == 409
    detail = r.json()["detail"]
    assert detail["code"] == "GUID_CONFLICT"
    assert "12345678-1234-4234-8234-123456789ABC" in detail["message"].upper()
    disk_conflicts = [c for c in detail["conflicts"] if c["guid"] == g_disk.upper()]
    assert disk_conflicts and disk_conflicts[0]["existing_copy_no"] == 1
    assert disk_conflicts[0]["incoming"]["identifier_type"] == "disk_guid"
    # PARTUUID 冲突也一并报出
    part_conflicts = [c for c in detail["conflicts"] if c["guid"] == g_part.upper()]
    assert part_conflicts and part_conflicts[0]["existing_copy_no"] == 1

    # 原名重复验收同样拒绝
    r = client.post("/api/v1/intake/same-disk-a.raw")
    assert r.status_code == 409 and r.json()["detail"]["code"] == "GUID_CONFLICT"

    # 库中仍只有 1 份、1 个正式文件，没有产生 copy-0002
    assert client.get("/api/v1/copies").json()["count"] == 1
    assert sorted(p.name for p in store.glob("copy-*.raw")) == ["copy-0001.raw"]
    assert not list((store / ".staging").iterdir())


def test_duplicate_partuuid_with_new_disk_guid_reports_copy_no(env):
    client, _, inbox, _, _ = env
    shared_part = "a1b2c3d4-e5f6-47a8-9b0c-112233445566"
    build_minimal_disk(inbox / "first.raw",
                       disk_guid="11111111-1111-4111-8111-111111111111",
                       part_guid=shared_part, name="第一块")
    assert client.post("/api/v1/intake/first.raw").status_code == 201

    # 第二块磁盘 GUID 全新，但 slot0 PARTUUID 复用了副本 #1 的原 PARTUUID
    build_minimal_disk(inbox / "second.raw",
                       disk_guid="22222222-2222-4222-8222-222222222222",
                       part_guid=shared_part, name="第二块")
    r = client.post("/api/v1/intake/second.raw")
    assert r.status_code == 409
    detail = r.json()["detail"]
    assert detail["code"] == "GUID_CONFLICT"
    c = next(c for c in detail["conflicts"] if c["guid"] == shared_part.upper())
    assert c["existing_copy_no"] == 1
    assert c["incoming"]["identifier_type"] == "partuuid"
    assert c["incoming"]["slot"] == 0
    assert c["existing"]["identifier_type"] == "partuuid"
    assert client.get("/api/v1/copies").json()["count"] == 1


# ---------------------------------------------------------------------------
# 3. 主备 GPT 验收：必须双表都有效且一致；缺文件/非法文件名
# ---------------------------------------------------------------------------

def test_intake_requires_both_tables_valid_and_consistent(tmp_path):
    cfg, inbox, store, _ = make_settings(tmp_path)
    client = make_client(cfg)
    try:
        fx = tmp_path / "fixtures"
        create_fixtures(fx)

        # 双坏 -> 409，带双方原因
        deliver_atomic(inbox, "both-bad.raw", (fx / "both-bad.raw").read_bytes())
        r = client.post("/api/v1/intake/both-bad.raw")
        assert r.status_code == 409
        d = r.json()["detail"]
        assert d["code"] == "INTAKE_TABLES_INVALID"
        assert d["primary_reason"] and d["backup_reason"]

        # 仅主表坏（备份有效）：生成流程会重建，但验收要求双表都过 -> 拒绝
        deliver_atomic(inbox, "bad-primary.raw", (fx / "bad-primary-header.raw").read_bytes())
        r = client.post("/api/v1/intake/bad-primary.raw")
        assert r.status_code == 409
        assert r.json()["detail"]["code"] == "INTAKE_TABLES_INVALID"

        # 双表各自 CRC 合法但数组不一致 -> 409 并定位 PARTUUID 字段
        deliver_atomic(inbox, "inconsistent.raw", (fx / "inconsistent.raw").read_bytes())
        r = client.post("/api/v1/intake/inconsistent.raw")
        assert r.status_code == 409
        d = r.json()["detail"]
        assert d["code"] == "INTAKE_TABLES_INCONSISTENT"
        assert any("UniquePartitionGUID" in p for p in d["problems"])

        # 收件目录中不存在的文件名 -> 404
        r = client.post("/api/v1/intake/does-not-exist.raw")
        assert r.status_code == 404
        assert r.json()["detail"]["code"] == "INBOX_FILE_NOT_FOUND"

        # 列表为空（来件文件还在 inbox，但没有任何入库记录）
        assert client.get("/api/v1/copies").json()["count"] == 0
        assert list(store.glob("copy-*.raw")) == []
        assert list((store / ".staging").iterdir()) == []
    finally:
        client.__exit__(None, None, None)


def test_safe_inbox_path_rejects_traversal():
    inbox = Path("/tmp/inbox-x")
    for bad in ["../etc/passwd", "a/../../b.raw", "sub/dir.raw", "..", ".", "a\\b.raw", ""]:
        with pytest.raises(intake_mod.IntakeRejected) as ei:
            intake_mod.safe_inbox_path(inbox, bad)
        assert ei.value.http_status == 400
    # 合法单层文件名通过
    p = intake_mod.safe_inbox_path(inbox, "灾备盘-01.raw")
    assert p == inbox / "灾备盘-01.raw"


# ---------------------------------------------------------------------------
# 4. 与生成共用上限；并发不超限、不重号
# ---------------------------------------------------------------------------

def test_cap_shared_between_intake_and_generation(tmp_path):
    cfg, inbox, store, master = make_settings(tmp_path, max_total=2)
    client = make_client(cfg)
    try:
        # 生成 1 份（#1，新 GUID）
        r = client.post("/api/v1/copies", json={"count": 1})
        assert r.status_code == 201, r.text
        assert r.json()["copies"][0]["copy_no"] == 1

        # 验收 1 份（#2，原 GUID）
        build_minimal_disk(inbox / "intake-1.raw",
                           disk_guid="33333333-3333-4333-8333-333333333333",
                           part_guid="44444444-4444-4444-8444-444444444444")
        r = client.post("/api/v1/intake/intake-1.raw")
        assert r.status_code == 201, r.text
        assert r.json()["copy_no"] == 2

        # 验收再 1 份 -> 共用上限 2，拒绝
        build_minimal_disk(inbox / "intake-2.raw",
                           disk_guid="55555555-5555-4555-8555-555555555555",
                           part_guid="66666666-6666-4666-8666-666666666666")
        r = client.post("/api/v1/intake/intake-2.raw")
        assert r.status_code == 400
        assert r.json()["detail"]["code"] == "TOO_MANY_COPIES"

        # 生成路径同样被同一上限挡住
        r = client.post("/api/v1/copies", json={"count": 1})
        assert r.status_code == 400
        assert r.json()["detail"]["code"] == "TOO_MANY_COPIES"

        assert client.get("/api/v1/copies").json()["count"] == 2
        assert sorted(p.name for p in store.glob("copy-*.raw")) == ["copy-0001.raw", "copy-0002.raw"]
    finally:
        client.__exit__(None, None, None)


def _call_intake(store: CopyStore, inbox: Path, name: str, cap: int):
    try:
        rec, _ = store.intake_from_inbox(inbox, name, max_total=cap)
        return ("ok", rec.copy_no, None)
    except intake_mod.IntakeRejected as exc:
        return ("conflict", None, exc.code)
    except gpt.GptError as exc:
        return ("error", None, exc.code)


def test_concurrent_same_file_exactly_one_accepts_and_reports_no(tmp_path):
    inbox = tmp_path / "inbox"
    inbox.mkdir()
    store = CopyStore(tmp_path / "copies")
    g = "99999999-9999-4999-8999-999999999999"
    build_minimal_disk(inbox / "same.raw", disk_guid=g,
                       part_guid="88888888-8888-4888-8888-888888888888")

    with ThreadPoolExecutor(max_workers=8) as pool:
        outcomes = list(pool.map(lambda _: _call_intake(store, inbox, "same.raw", 100), range(8)))

    oks = [o for o in outcomes if o[0] == "ok"]
    conflicts = [o for o in outcomes if o[0] == "conflict"]
    assert len(oks) == 1 and oks[0][1] == 1
    assert len(conflicts) == 7 and all(code == "GUID_CONFLICT" for _, _, code in conflicts)
    assert store.count() == 1
    assert store._inflight_slots == 0  # 所有名额都已提交或归还
    assert sorted(p.name for p in (tmp_path / "copies").glob("copy-*.raw")) == ["copy-0001.raw"]
    assert list((tmp_path / "copies" / ".staging").iterdir()) == []

    # 冲突响应明细在真实路由层再验一次副本号（直接走 store 异常对象由路由映射，
    # 这里确认索引中该 GUID 归属 #1）
    index = intake_mod.build_library_guid_index(store.list_records())
    owners = index[g]
    assert [(o.copy_no, o.role) for o in owners] == [(1, "disk_guid")]


def test_concurrent_distinct_files_cap_never_exceeded(tmp_path):
    inbox = tmp_path / "inbox"
    inbox.mkdir()
    store_dir = tmp_path / "copies"
    store = CopyStore(store_dir)
    cap = 3
    names = []
    for i in range(8):
        name = f"disc-{i}.raw"
        names.append(name)
        build_minimal_disk(
            inbox / name,
            disk_guid=uuid.uuid4(),
            part_guid=uuid.uuid4(),
            name=f"并发盘{i}",
        )

    with ThreadPoolExecutor(max_workers=8) as pool:
        outcomes = list(pool.map(lambda n: _call_intake(store, inbox, n, cap), names))

    oks = sorted(no for status, no, _ in outcomes if status == "ok")
    rejections = [code for status, _, code in outcomes if status != "ok"]
    assert oks == [1, 2, 3]
    assert len(rejections) == 5
    assert all(code == "TOO_MANY_COPIES" for code in rejections)
    assert store.count() == cap
    assert store._inflight_slots == 0
    assert sorted(p.name for p in store_dir.glob("copy-*.raw")) == [
        "copy-0001.raw", "copy-0002.raw", "copy-0003.raw"
    ]
    assert list((store_dir / ".staging").iterdir()) == []

    # 模拟重启：注册表持久化的 3 条记录都能加载，副本号连续
    reopened = CopyStore(store_dir)
    assert reopened.count() == 3
    assert sorted(r.copy_no for r in reopened.list_records()) == [1, 2, 3]
    assert all(r.origin == "intake" for r in reopened.list_records())


def test_mixed_intake_and_generation_concurrent_cap(tmp_path):
    """验收与生成在多线程下共享上限：5 个并发请求、cap=4 -> 恰好 4 份入库、1 个超限。"""
    inbox = tmp_path / "inbox"
    inbox.mkdir()
    store = CopyStore(tmp_path / "copies")
    master = tmp_path / "sample-master.raw"
    build_sample_master(master)
    inspection = gpt.inspect_path(master)
    decision = gpt.adjudicate(inspection)

    # 3 个不同的验收入件
    for i in range(3):
        build_minimal_disk(
            inbox / f"mix-intake-{i}.raw",
            disk_guid=uuid.uuid4(), part_guid=uuid.uuid4(), name=f"混合验收{i}",
        )

    def do_intake(i: int):
        try:
            rec, _ = store.intake_from_inbox(inbox, f"mix-intake-{i}.raw", max_total=4)
            return ("intake-ok", rec.copy_no)
        except gpt.GptError as exc:
            return ("reject", exc.code)

    def do_generate(_i: int):
        try:
            _, recs = store.create_batch(master, inspection, decision, 1, max_total=4)
            return ("gen-ok", recs[0].copy_no)
        except gpt.GptError as exc:
            return ("reject", exc.code)

    jobs = [("i", i) for i in range(3)] + [("g", i) for i in range(2)]
    with ThreadPoolExecutor(max_workers=5) as pool:
        futs = []
        for kind, i in jobs:
            futs.append(pool.submit(do_intake if kind == "i" else do_generate, i))
        outcomes = [f.result() for f in futs]

    oks = [o for o in outcomes if o[0].endswith("-ok")]
    rejects = [o for o in outcomes if o[0] == "reject"]
    assert len(oks) == 4, outcomes
    assert len(rejects) == 1 and rejects[0][1] == "TOO_MANY_COPIES", outcomes
    nos = sorted(no for _, no in oks)
    assert nos == [1, 2, 3, 4]
    assert store.count() == 4
    assert store._inflight_slots == 0
    assert sorted(p.name for p in (tmp_path / "copies").glob("copy-*.raw")) == [
        f"copy-{i:04d}.raw" for i in range(1, 5)
    ]
    assert list((tmp_path / "copies" / ".staging").iterdir()) == []
    origins = {r.origin for r in store.list_records()}
    assert "intake" in origins and "generated" in origins


# ---------------------------------------------------------------------------
# 5. 失败/中断未入库镜像：重启前后都查不到；暂存清扫；注册表悬空行过滤
# ---------------------------------------------------------------------------

def test_interrupted_and_rejected_images_invisible_before_and_after_restart(tmp_path):
    cfg, inbox, store, _ = make_settings(tmp_path)
    client = make_client(cfg)
    try:
        fx = tmp_path / "fixtures"
        create_fixtures(fx)
        deliver_atomic(inbox, "both-bad.raw", (fx / "both-bad.raw").read_bytes())

        # 验收失败：HTTP 409，且没有任何副本可查
        r = client.post("/api/v1/intake/both-bad.raw")
        assert r.status_code == 409
        assert client.get("/api/v1/copies/1").status_code == 404

        # 模拟进程被 kill -9 时留在 .staging 的半截镜像
        stale = store / ".staging" / "accept-deadbeef-copy-0009.raw"
        stale.write_bytes(b"\x00" * (1024 * 1024))
        assert stale.exists()

        # 模拟“注册表已提交但镜像改名前崩溃”留下的悬空记录（文件不存在）
        registry = store / "registry.json"
        registry.write_text(
            '{"schema":"gpt-dr-copy-registry/1","next_copy_no":6,'
            '"copies":[{"copy_no":5,"batch_id":"accept-crash","filename":"copy-0005.raw",'
            '"created_at":"2026-12-06T00:00:00Z","source_table":"primary",'
            '"mode":"intake-both-consistent","size_bytes":1048576,'
            '"disk_guid":"aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa",'
            '"partitions":[],"sha256":null,"origin":"intake","inbox_name":"crash.raw"}]}',
            encoding="utf-8",
        )

        # 重启：新建 CopyStore —— 启动清扫暂存；悬空注册表行因文件缺失被过滤
        reopened = CopyStore(store)
        assert list((store / ".staging").iterdir()) == []
        assert reopened.count() == 0
        assert reopened.get(5) is None

        # 路由层同样查不到 #1/#5
        assert client.get("/api/v1/copies/1").status_code == 404
        assert client.get("/api/v1/copies/5").status_code == 404
        assert client.get("/api/v1/copies").json()["count"] == 0
    finally:
        client.__exit__(None, None, None)


# ---------------------------------------------------------------------------
# 6. 同名换件：钉住 inode 的机制 + 换件后按当前文件名验收
# ---------------------------------------------------------------------------

def test_pinned_fd_keeps_original_inode_after_atomic_rename(tmp_path):
    """锁定实现所依赖的 Linux 语义：单个 fd 打开后，路径被 rename 替换不影响读。"""
    old = tmp_path / "swap.raw"
    old_payload = b"A" * (4 * 1024 * 1024)
    new = tmp_path / "new.raw"
    new_payload = b"B" * (4 * 1024 * 1024)
    old.write_bytes(old_payload)
    new.write_bytes(new_payload)

    fd = os.open(old, os.O_RDONLY)
    try:
        os.replace(new, old)  # 同名原子替换（来件的标准投递/替换方式）
        chunks = []
        while True:
            chunk = os.read(fd, 1024 * 1024)
            if not chunk:
                break
            chunks.append(chunk)
        pinned = b"".join(chunks)
    finally:
        os.close(fd)

    assert pinned == old_payload          # 钉住的是打开时的旧镜像（完整、无拼接）
    assert old.read_bytes() == new_payload  # 路径名现在指向新镜像


def test_intake_after_same_name_swap_uses_current_named_image(tmp_path):
    inbox = tmp_path / "inbox"
    inbox.mkdir()
    store = CopyStore(tmp_path / "copies")
    disk_a = build_minimal_disk(inbox / "swap.raw",
                               disk_guid="aaaaaaaa-0000-4000-8000-000000000001",
                               part_guid="bbbbbbbb-0000-4000-8000-000000000001", name="A")
    disk_b = build_minimal_disk(tmp_path / "version-b.raw",
                               disk_guid="aaaaaaaa-0000-4000-8000-000000000002",
                               part_guid="bbbbbbbb-0000-4000-8000-000000000002", name="B")
    # 同名文件在验收前被原子换成 B
    os.replace(tmp_path / "version-b.raw", inbox / "swap.raw")

    rec, report = store.intake_from_inbox(inbox, "swap.raw", max_total=100)
    assert rec.copy_no == 1
    assert rec.disk_guid == disk_b["disk_guid"]
    assert rec.sha256 == disk_b["sha256"]
    assert report["sha256"] == disk_b["sha256"]
    # 正式文件字节即换入的 B 镜像（B 的原路径已被 rename 移走，用哈希比对）
    assert hashlib.sha256((store.dir / rec.filename).read_bytes()).hexdigest() == disk_b["sha256"]
    assert store.count() == 1


# ---------------------------------------------------------------------------
# 7. /healthz 与 /api/v1/inbox
# ---------------------------------------------------------------------------

def test_healthz_reports_inbox_and_shared_cap(env):
    client, cfg, inbox, _, _ = env
    h = client.get("/healthz").json()
    assert h["status"] == "ok"
    assert h["inbox_dir"] == str(inbox)
    assert h["inbox_file_count"] == 0
    assert h["inbox_and_store_same_filesystem"] is True
    assert h["max_total_copies"] == cfg.max_total_copies

    build_minimal_disk(inbox / "one.raw")
    h = client.get("/healthz").json()
    assert h["inbox_file_count"] == 1
    listing = client.get("/api/v1/inbox").json()
    assert listing["count"] == 1
    assert listing["files"][0]["filename"] == "one.raw"
    # 子目录不算来件文件
    (inbox / "subdir").mkdir()
    assert client.get("/api/v1/inbox").json()["count"] == 1
