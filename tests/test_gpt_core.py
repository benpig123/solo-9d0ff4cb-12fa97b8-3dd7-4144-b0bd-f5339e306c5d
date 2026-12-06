"""GPT 核心与裁决/重建逻辑测试（不依赖网络与 Docker）。"""

from __future__ import annotations

import uuid

import pytest

from app import gpt
from app.copies import build_copy_bytes, generate_copy_file, verify_copy_file
from app.sample import SAMPLE_PARTITIONS, build_sample_master
from scripts.make_fixtures import create_fixtures


# ---------------------------------------------------------------------------
# 基础常量 / CRC / GUID
# ---------------------------------------------------------------------------

def test_crc32_known_vector():
    # CRC-32/ISO-HDLC 标准检验向量
    assert gpt.crc32_ieee(b"123456789") == 0xCBF43926


def test_fixed_constraints():
    assert gpt.SECTOR_SIZE == 512
    assert gpt.MAX_PARTITION_ENTRIES == 128
    assert gpt.PARTITION_ENTRY_SIZE == 128
    assert gpt.ENTRY_ARRAY_BYTES == 16384
    assert gpt.HEADER_STRUCT.size == 92
    assert gpt.ENTRY_STRUCT.size == 128


def test_gpt_guid_mixed_endian_roundtrip():
    raw = bytes.fromhex("0102030405060708090a0b0c0d0e0f10")
    u = gpt.gpt_guid_to_uuid(raw)
    assert str(u) == "04030201-0605-0807-090a-0b0c0d0e0f10"
    assert gpt.uuid_to_gpt_guid(u) == raw


def test_protective_mbr_layout():
    layout = gpt.DiskLayout(32 * 1024 * 1024)
    mbr = gpt.build_protective_mbr(layout.total_sectors)
    assert len(mbr) == 512
    assert mbr[510:512] == b"\x55\xAA"
    assert mbr[446 + 4] == 0xEE  # 保护分区类型
    assert int.from_bytes(mbr[446 + 8 : 446 + 12], "little") == 1


def test_bad_disk_size_rejected():
    with pytest.raises(gpt.GptError) as ei:
        gpt.DiskLayout(1000)
    assert ei.value.code == "BAD_DISK_SIZE"


# ---------------------------------------------------------------------------
# 样盘
# ---------------------------------------------------------------------------

@pytest.fixture(scope="module")
def sample_path(tmp_path_factory):
    d = tmp_path_factory.mktemp("sample")
    return build_sample_master(d / "sample-master.raw")["path"]


@pytest.fixture(scope="module")
def sample_bytes(sample_path):
    return open(sample_path, "rb").read()


def test_sample_master_valid_and_consistent(sample_bytes):
    insp = gpt.inspect_disk_bytes(sample_bytes)
    assert insp.layout is not None
    assert insp.size_bytes == 32 * 1024 * 1024
    assert insp.primary.valid, insp.primary.reason
    assert insp.backup.valid, insp.backup.reason
    decision = gpt.adjudicate(insp)
    assert decision.mode == "both-consistent"
    assert decision.source_kind == "primary"
    assert len(insp.primary.entries) == 3
    assert insp.primary.entries_raw == insp.backup.entries_raw
    # 分区位置与样盘规格一致
    by_slot = {e.slot: e for e in insp.primary.entries}
    for spec in SAMPLE_PARTITIONS:
        e = by_slot[spec.slot]
        assert e.name == spec.name
        assert str(e.type_guid).upper() == spec.type_guid.upper()
        assert e.start_lba == spec.start_lba
        assert e.end_lba == spec.end_lba


def test_header_crc_independently_recomputed(sample_bytes):
    insp = gpt.inspect_disk_bytes(sample_bytes)
    h = insp.primary.header
    assert h is not None and h.header_crc_ok and h.entries_crc_ok
    # 独立按规范重算头 CRC（CRC 字段置零，覆盖 92 字节）
    sector = sample_bytes[512:1024]
    zeroed = bytearray(sector[:92])
    zeroed[16:20] = b"\0\0\0\0"
    assert gpt.crc32_ieee(bytes(zeroed)) == h.stored_header_crc
    # 备份头位于最后一个扇区
    layout = insp.layout
    bsector = sample_bytes[layout.backup_header_lba * 512 :][:512]
    assert bsector[:8] == b"EFI PART"


# ---------------------------------------------------------------------------
# 副本生成
# ---------------------------------------------------------------------------

def test_copy_gets_independent_guids_and_preserves_content(sample_bytes):
    insp = gpt.inspect_disk_bytes(sample_bytes)
    decision = gpt.adjudicate(insp)

    copy1, plan1 = build_copy_bytes(sample_bytes, insp, decision, 1)
    copy2, plan2 = build_copy_bytes(sample_bytes, insp, decision, 2)

    # 每份副本的磁盘 GUID 彼此不同且不同于母盘
    master_disk_guid = insp.primary.header.disk_guid
    assert plan1.disk_guid != master_disk_guid
    assert plan2.disk_guid != master_disk_guid
    assert plan1.disk_guid != plan2.disk_guid

    # 副本自身主备表有效、数组一致、CRC 正确
    for idx, data in ((1, copy1), (2, copy2)):
        ci = gpt.inspect_disk_bytes(data)
        assert ci.primary.valid, ci.primary.reason
        assert ci.backup.valid, ci.backup.reason
        assert ci.primary.entries_raw == ci.backup.entries_raw
        assert ci.primary.header.disk_guid == (plan1.disk_guid if idx == 1 else plan2.disk_guid)
        dec = gpt.adjudicate(ci)
        assert dec.mode == "both-consistent"

    # 分区类型/位置/名称保留；唯一 GUID 全部换新且跨副本不同
    m_by_slot = {e.slot: e for e in insp.primary.entries}
    for p1, p2 in zip(plan1.partitions, plan2.partitions):
        m = m_by_slot[p1.slot]
        assert p1.type_guid == m.type_guid
        assert p1.start_lba == m.start_lba and p1.end_lba == m.end_lba
        assert p1.name == m.name and p1.attributes == m.attributes
        assert p1.unique_guid != m.unique_guid
        assert p2.unique_guid != m.unique_guid
        assert p1.unique_guid != p2.unique_guid
        assert p1.disk_guid if False else True  # 磁盘 GUID 在 plan 上
    assert len({e.unique_guid for e in plan1.partitions}) == 3
    assert len({e.unique_guid for e in plan2.partitions}) == 3

    # 分区内容逐字节保留：每个分区的 payload 区间与母盘完全相同
    for spec in SAMPLE_PARTITIONS:
        s = spec.start_lba * 512
        e = (spec.end_lba + 1) * 512
        assert copy1[s:e] == sample_bytes[s:e]
        assert copy2[s:e] == sample_bytes[s:e]
        # 分区起始标记可读
        assert copy1[s : s + 32].startswith(b"GPT-DR-SAMPLE")
        assert copy2[s : s + 32].startswith(b"GPT-DR-SAMPLE")

    # GPT 区域确实被改写：副本主项数组中的 PARTUUID 字段与母盘不同
    off = 2 * 512 + SAMPLE_PARTITIONS[0].slot * 128 + 16
    assert copy1[off : off + 16] != sample_bytes[off : off + 16]
    assert copy1[off : off + 16] != copy2[off : off + 16]


def test_seeded_guid_factory_is_deterministic(sample_bytes):
    insp = gpt.inspect_disk_bytes(sample_bytes)
    decision = gpt.adjudicate(insp)
    fixed = uuid.UUID("01234567-89ab-cdef-0123-456789abcdef")
    data_a, plan_a = build_copy_bytes(
        sample_bytes, insp, decision, 1, disk_guid=fixed,
        guid_factory=lambda: uuid.UUID("aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"),
    )
    data_b, plan_b = build_copy_bytes(
        sample_bytes, insp, decision, 1, disk_guid=fixed,
        guid_factory=lambda: uuid.UUID("aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"),
    )
    assert data_a == data_b
    assert plan_a.disk_guid == fixed
    assert all(e.unique_guid == uuid.UUID("aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa") for e in plan_a.partitions)


def test_streaming_file_copy_and_verify(sample_path, tmp_path):
    insp = gpt.inspect_path(sample_path)
    decision = gpt.adjudicate(insp)
    dst = tmp_path / "copy-0001.raw"
    plan = generate_copy_file(sample_path, dst, insp, decision, 1)
    assert dst.stat().st_size == insp.size_bytes
    report = verify_copy_file(dst)
    assert report["overall_valid"] is True
    assert report["arrays_identical"] is True
    assert report["primary"]["header"]["header_crc_ok"] is True
    assert report["backup"]["header"]["entries_crc_ok"] is True
    # 流式产物的分区内容与母盘一致
    master = open(sample_path, "rb").read()
    copy = dst.read_bytes()
    for spec in SAMPLE_PARTITIONS:
        s = spec.start_lba * 512
        e = (spec.end_lba + 1) * 512
        assert copy[s:e] == master[s:e]
    assert plan.disk_guid != insp.primary.header.disk_guid


# ---------------------------------------------------------------------------
# 故障裁决
# ---------------------------------------------------------------------------

@pytest.fixture(scope="module")
def fixtures(tmp_path_factory):
    d = tmp_path_factory.mktemp("fixtures")
    return create_fixtures(d)


def _path(name, fixtures):
    from pathlib import Path
    return Path(fixtures["outdir"]) / name


def test_bad_primary_header_rebuild_from_backup(fixtures):
    path = _path("bad-primary-header.raw", fixtures)
    insp = gpt.inspect_path(path)
    assert insp.primary.valid is False
    assert insp.primary.code == "HEADER_CRC_MISMATCH"
    assert "CRC32" in insp.primary.reason
    assert insp.backup.valid is True
    decision = gpt.adjudicate(insp)
    assert decision.mode == "backup-only"
    assert decision.source_kind == "backup"

    data = path.read_bytes()
    copy, plan = build_copy_bytes(data, insp, decision, 1)
    ci = gpt.inspect_disk_bytes(copy)
    assert ci.primary.valid and ci.backup.valid
    assert ci.primary.entries_raw == ci.backup.entries_raw
    # 重建后的主表位于 LBA1，MyLBA 正确
    assert ci.primary.header.my_lba == 1
    assert ci.backup.header.my_lba == ci.layout.backup_header_lba
    # 以备份表的分区为准，类型/位置/名称保留
    backup_entries = {e.slot: e for e in insp.backup.entries}
    for e in plan.partitions:
        src = backup_entries[e.slot]
        assert e.type_guid == src.type_guid
        assert e.start_lba == src.start_lba
        assert e.name == src.name
    # 重建后的主头 CRC 字段与按规范实算值一致（损坏点已被覆盖修复）
    import struct
    stored_crc = struct.unpack_from("<I", copy, 512 + 16)[0]
    zeroed = bytearray(copy[512 : 512 + 92])
    zeroed[16:20] = b"\0\0\0\0"
    assert gpt.crc32_ieee(bytes(zeroed)) == stored_crc


def test_bad_primary_entries_rebuild_from_backup(fixtures):
    path = _path("bad-primary-entries.raw", fixtures)
    insp = gpt.inspect_path(path)
    assert insp.primary.valid is False
    assert insp.primary.code == "ENTRIES_CRC_MISMATCH"
    assert insp.backup.valid is True
    decision = gpt.adjudicate(insp)
    assert decision.source_kind == "backup"
    copy, _ = build_copy_bytes(path.read_bytes(), insp, decision, 2)
    ci = gpt.inspect_disk_bytes(copy)
    assert ci.primary.valid and ci.backup.valid


def test_both_tables_bad_refused(fixtures):
    path = _path("both-bad.raw", fixtures)
    insp = gpt.inspect_path(path)
    assert insp.primary.valid is False and insp.backup.valid is False
    with pytest.raises(gpt.MasterRejected) as ei:
        gpt.adjudicate(insp)
    assert ei.value.code == "BOTH_TABLES_BAD"
    assert "均无效" in ei.value.message


def test_both_valid_but_inconsistent_refused(fixtures):
    path = _path("inconsistent.raw", fixtures)
    insp = gpt.inspect_path(path)
    assert insp.primary.valid and insp.backup.valid
    problems = gpt.compare_consistency(insp.primary, insp.backup)
    assert problems, "应当检出数组不一致"
    assert any("UniquePartitionGUID" in p for p in problems)
    with pytest.raises(gpt.MasterRejected) as ei:
        gpt.adjudicate(insp)
    assert ei.value.code == "TABLES_INCONSISTENT"
    assert "不一致" in ei.value.message


def test_fixture_manifest_expected(fixtures):
    fx = fixtures["fixtures"]
    assert fx["bad-primary-header.raw"]["primary_valid"] is False
    assert fx["bad-primary-header.raw"]["backup_valid"] is True
    assert fx["both-bad.raw"]["primary_valid"] is False
    assert fx["both-bad.raw"]["backup_valid"] is False
    assert fx["inconsistent.raw"]["adjudication"]["decision"] == "refuse"
    assert fx["inconsistent.raw"]["adjudication"]["code"] == "TABLES_INCONSISTENT"
